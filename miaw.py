import os
import json
import uuid
import asyncio
import requests
import logging
from typing import Dict, Any, Optional, List

logger = logging.getLogger(__name__)

class Miaw():
    def __init__(self):
        self.scrt_url = os.getenv("SALESFORCE_SCRT_URL")
        self.org_id = os.getenv("SALESFORCE_ORG_ID")
        self.developer_name = os.getenv("SALESFORCE_ES_DEVELOPER_NAME")
        self.capabilities_version = os.getenv("SALESFORCE_CAPABILITIES_VERSION", "258")

        if not all([self.scrt_url, self.org_id, self.developer_name]):
            raise ValueError("Missing required environment variables for MIAW: SALESFORCE_SCRT_URL, SALESFORCE_ORG_ID, SALESFORCE_ES_DEVELOPER_NAME")

    def _get_access_token(self) -> str:
        """Gets an unauthenticated access token from Salesforce (New Guest Session)."""
        url = f"{self.scrt_url}/iamessage/v1/authorization/unauthenticated/accessToken"
        payload = {
            "orgId": self.org_id,
            "developerName": self.developer_name,
            "capabilitiesVersion": self.capabilities_version
        }
        response = requests.post(url, json=payload, headers={"Content-Type": "application/json"})
        response.raise_for_status()
        return response.json()["accessToken"]

    def _refresh_token(self, current_token: str) -> str:
        """Refreshes the JWT access token to maintain continuity of the guest session."""
        url = f"{self.scrt_url}/iamessage/v1/authorization/continuityAccessToken"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {current_token}"}
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        return response.json()["accessToken"]

    def _create_conversation(self, token: str) -> str:
        """Creates a new conversation in Salesforce."""
        url = f"{self.scrt_url}/iamessage/v1/conversation"
        payload = {"language": "en"}
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        response = requests.post(url, json=payload, headers=headers)
        response.raise_for_status()
        return response.json()["conversationId"]

    def _send_message(self, token: str, conversation_id: str, text: str):
        """Sends a message to the conversation."""
        url = f"{self.scrt_url}/iamessage/v1/conversation/{conversation_id}/message"
        payload = {
            "id": str(uuid.uuid4()),
            "messageType": "StaticContentMessage",
            "staticContent": {"formatType": "Text", "text": text},
            "language": "en"
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        requests.post(url, json=payload, headers=headers).raise_for_status()

    def _get_entries(self, token: str, conversation_id: str, limit: int = 50) -> List[Dict]:
        """Retrieves the conversation history."""
        url = f"{self.scrt_url}/iamessage/v1/queries/conversation/{conversation_id}/entries"
        payload = {
            "entryTypeFilter": ["Message", "ParticipantChanged", "RoutingResult"],
            "direction": "FromEnd",
            "limit": limit
        }
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        response = requests.post(url, json=payload, headers=headers)
        response.raise_for_status()
        return response.json().get("conversationEntries", [])

    def _get_routing_status(self, token: str, conversation_id: str) -> str:
        """Retrieves the routing status of the conversation."""
        url = f"{self.scrt_url}/iamessage/v1/queries/conversation/{conversation_id}/status"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        return response.json().get("routingStatus", "UNKNOWN")

    async def _wait_for_conversation_ready(self, token: str, conversation_id: str) -> bool:
        """
        Waits for the conversation to be fully initialized.
        Criteria:
        1. Routing Status is 'ROUTED'.
        2. The Agent/Chatbot has joined and sent an initial message (Welcome message).
        """
        max_retries = 20 # 40 seconds max
        sleep_interval = 2

        for _ in range(max_retries):
            try:
                status = self._get_routing_status(token, conversation_id)
                logger.info(f"Conversation routing status: {status}")
                entries = self._get_entries(token, conversation_id)
                
                # Check if status is ROUTED
                if status == "ROUTED":
                    # Check if Agent/Chatbot has sent a message
                    bot_messages = [
                        e for e in entries 
                        if e.get("entryType") == "Message" 
                        and e.get("sender", {}).get("role") in ["Chatbot", "Agent"]
                    ]
                    
                    if bot_messages:
                        return True
            except Exception as e:
                logger.warning(f"Error checking conversation readiness: {e}")
            
            await asyncio.sleep(sleep_interval)
        
        return False

    def _extract_text_from_entry(self, entry: Dict) -> Any:
        """Helper to parse the entryPayload from Salesforce."""
        try:
            payload_str = entry.get("entryPayload")
            if not payload_str:
                return ""
                
            if isinstance(payload_str, str):
                try:
                    payload = json.loads(payload_str)
                except json.JSONDecodeError:
                    return str(payload_str)
            else:
                payload = payload_str

            logger.debug(f"Response payload: {payload}")    
            abstract_msg = payload.get("abstractMessage", {})
            static_content = abstract_msg.get("staticContent", {})
            
            format_type = static_content.get("formatType")
            
            if format_type == "Text":
                return static_content.get("text", "")
            elif format_type == "ExperienceType":
                # Return both message and values for ExperienceType
                return {
                    "message": static_content.get("message", ""),
                    "values": static_content.get("values", [])
                }
                
            return "[Non-text message received]"
        except Exception as e:
            return f"[Error parsing message: {str(e)}]"

    async def process_message(
        self,
        message: str,
        user_context: Dict[str, Any],
        session_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Process a message, creating a new MIAW conversation if needed.

        Args:
            message: User message text.
            user_context: Dict with optional "name" and "email" keys.
            session_data: Existing session state from the caller, with keys
                          "conversation_id" and "access_token".
                          Pass None to start a new conversation.

        Returns:
            Dict with "agentResponse", "sessionData",
            and optionally "isError".
        """
        safe_session = (
            {k: ("***" if k == "access_token" else v) for k, v in session_data.items()}
            if session_data
            else None
        )
        logger.info("process_message called: session_data=%s, message=%s", safe_session, message)

        token = None
        conversation_id = None

        # --- Resume Session ---
        if session_data:
            conversation_id = session_data.get("conversation_id")
            stored_token = session_data.get("access_token")

            if conversation_id and stored_token:
                try:
                    logger.info("Refreshing token for conversation %s", conversation_id)
                    token = self._refresh_token(stored_token)
                except Exception as e:
                    logger.warning(
                        "Failed to refresh token for %s: %s. Starting new session.",
                        conversation_id, e,
                    )
                    conversation_id = None
                    token = None

        # --- New Session ---
        if not conversation_id or not token:
            try:
                logger.info("Starting new Guest Session")
                token = self._get_access_token()
                conversation_id = self._create_conversation(token)
                logger.info("Created new conversation %s", conversation_id)

                is_ready = await self._wait_for_conversation_ready(token, conversation_id)
                if not is_ready:
                    return {
                        "agentResponse": "Timed out waiting for agent to join new conversation.",
                        "sessionData": {"conversation_id": "", "access_token": ""},
                        "isError": True,
                    }
            except Exception as e:
                return {
                    "agentResponse": f"Failed to initialize conversation: {e}",
                    "sessionData": {"conversation_id": "", "access_token": ""},
                    "isError": True,
                }

        def _make_session_data() -> Dict[str, Any]:
            return {"conversation_id": conversation_id, "access_token": token}

        # Snapshot existing message IDs
        existing_msg_ids: set = set()
        try:
            entries = self._get_entries(token, conversation_id)
            existing_msg_ids = {e["id"] for e in entries}
        except Exception as e:
            logger.warning("Failed to snapshot entries: %s", e)

        # Send User Message
        try:
            self._send_message(token, conversation_id, message)
            logger.info("Message sent to conversation %s", conversation_id)
        except Exception as e:
            return {
                "agentResponse": f"Send Message Failed: {e}",
                "sessionData": _make_session_data(),
                "isError": True,
            }

        # Poll for Agent Response
        max_retries = 20
        sleep_interval = 2

        for _ in range(max_retries):
            await asyncio.sleep(sleep_interval)

            try:
                entries = self._get_entries(token, conversation_id)

                if not entries:
                    continue

                messages = [
                    e for e in entries
                    if e.get("entryType") == "Message"
                ]
                messages.sort(key=lambda x: x.get("transcriptedTimestamp", 0))

                if not messages:
                    continue

                latest_message = messages[-1]
                sender_role = latest_message.get("sender", {}).get("role")
                msg_id = latest_message.get("id")

                if sender_role in ["Chatbot", "Agent"] and msg_id not in existing_msg_ids:
                    text_content = self._extract_text_from_entry(latest_message)
                    return {
                        "agentResponse": text_content,
                        "sessionData": _make_session_data(),
                    }

            except Exception as e:
                logger.error("Error polling Salesforce: %s", e)
                continue

        return {
            "agentResponse": "Message sent to support. Waiting for agent assignment or reply...",
            "sessionData": _make_session_data(),
        }