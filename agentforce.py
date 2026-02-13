import os
import json
import logging
import uuid
import requests
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)

class Agentforce():
    def __init__(self):
        self.token_url = os.getenv("AGENTFORCE_TOKEN_URL")
        self.session_url = os.getenv("AGENTFORCE_SESSION_URL")
        self.instance_url = os.getenv("SALESFORCE_INSTANCE_URL")
        
        if not all([self.token_url, self.session_url, self.instance_url]):
            raise ValueError("Missing required environment variables for Agentforce: AGENTFORCE_TOKEN_URL, AGENTFORCE_SESSION_URL, SALESFORCE_INSTANCE_URL")

    async def _get_new_session(self, user_info_str: str) -> tuple[str, str, str]:
        """Gets a token, creates a session, and returns (session_id, access_token, welcome_message)."""
        logger.info("Getting new Agentforce session")
        # 1. Get Access Token
        logger.debug("Fetching token from: %s", self.token_url)
        token_res = requests.get(self.token_url, headers={'Cookie': 'CookieConsentPolicy=0:1'})
        logger.debug("Token response status: %s", token_res.status_code)
        token_res.raise_for_status()
        access_token = token_res.json()["access_token"]
        logger.debug("Access token acquired")

        # 2. Create Session
        logger.debug("Creating session at: %s", self.session_url)
        payload = {
            "externalSessionKey": str(uuid.uuid4()),
            "instanceConfig": {"endpoint": self.instance_url},
            "streamingCapabilities": {"chunkTypes": ["Text"]},
            "bypassUser": True,
            "variables": [
                {
                    "name": "$Context.EndUserId",
                    "type": "Text",
                    "value": user_info_str
                }
            ]
        }
        
        headers = {
            'X-Request-ID': str(uuid.uuid4()), 
            'content-type': 'application/json', 
            'Authorization': f'Bearer {access_token}'
        }
        
        logger.debug("Posting to session URL")
        session_res = requests.post(self.session_url, headers=headers, data=json.dumps(payload))
        logger.debug("Session creation response status: %s", session_res.status_code)
        logger.debug("Session creation response body: %s", session_res.text)
        session_res.raise_for_status()
        
        session_data = session_res.json()
        new_session_id = session_data["sessionId"]
        welcome_message = session_data["messages"][0]["message"]

        return new_session_id, access_token, welcome_message

    async def _send_message_api(self, sid: str, token: str, seq: int, text: str) -> requests.Response:
        messages_url = f"https://api.salesforce.com/einstein/ai-agent/v1/sessions/{sid}/messages"
        logger.debug("Sending message to %s", messages_url)
        logger.debug("Message text: %s", text)
        payload = {"message": {"sequenceId": seq, "type": "Text", "text": text}}
        headers = {
            'X-Request-ID': str(uuid.uuid4()), 
            'content-type': 'application/json', 
            'Authorization': f'Bearer {token}'
        }
        response = requests.post(messages_url, headers=headers, data=json.dumps(payload))
        logger.debug("Message response status: %s", response.status_code)
        logger.debug("Message response body: %s", response.text)
        return response

    async def process_message(
        self,
        message: str,
        user_context: Dict[str, Any],
        session_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Process a message, creating a new Agentforce session if needed.

        Args:
            message: User message text.
            user_context: Dict with optional "name" and "email" keys.
            session_data: Existing session state from the caller, with keys
                          "agentforce_session_id", "access_token", "sequence_id".
                          Pass None to start a new session.

        Returns:
            Dict with "agentforceSessionId", "agentResponse", "sessionData",
            and optionally "isError".
        """
        safe_session = {k: ("***" if k == "access_token" else v) for k, v in session_data.items()} if session_data else None
        logger.info("process_message called: session_data=%s, message=%s", safe_session, message)
        user_name = user_context.get("name", "User")
        user_email = user_context.get("email", "")
        user_info_str = f"{user_name} ({user_email})" if user_email else user_name

        # --- Start New Session ---
        if not session_data:
            logger.info("Starting new Agentforce session")
            try:
                new_session_id, access_token, welcome_message = await self._get_new_session(user_info_str)
                logger.info("New Agentforce session created: %s", new_session_id)

                sequence_id = 1

                response = await self._send_message_api(new_session_id, access_token, sequence_id, message)
                response.raise_for_status()

                logger.debug("Full agent response: %s", response.json())
                query_response_message = response.json()["messages"][0]

                return {
                    "agentforceSessionId": new_session_id,
                    "agentResponse": query_response_message,
                    "sessionData": {
                        "agentforce_session_id": new_session_id,
                        "access_token": access_token,
                        "sequence_id": sequence_id + 1,
                    },
                }
            except Exception as e:
                return {"agentResponse": f"Error starting Agentforce session: {e}", "agentforceSessionId": "", "isError": True}

        # --- Continue Session ---
        sid = session_data["agentforce_session_id"]
        token = session_data["access_token"]
        seq = session_data["sequence_id"]
        try:
            response = await self._send_message_api(sid, token, seq, message)

            # Handle token expiry: retry once as a brand-new session
            if response.status_code == 401:
                logger.warning("401 received, retrying with new session")
                return await self.process_message(message, user_context, session_data=None)

            response.raise_for_status()
            logger.debug("Full agent response: %s", response.json())
            agent_message = response.json()["messages"][0]

            return {
                "agentforceSessionId": sid,
                "agentResponse": agent_message,
                "sessionData": {
                    "agentforce_session_id": sid,
                    "access_token": token,
                    "sequence_id": seq + 1,
                },
            }
        except Exception as e:
            return {"agentResponse": f"Error communicating with Agentforce: {e}", "agentforceSessionId": sid, "isError": True}