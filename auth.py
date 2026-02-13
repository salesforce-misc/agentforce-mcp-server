"""
Salesforce OAuth2 Authentication

Implements OAuth2 Authorization Code flow with Salesforce.
Users login with their Salesforce credentials, compatible with ChatGPT.

Usage:
    from auth import oauth2_required, get_current_user
    
    @mcp.custom_route("/api/protected", methods=["GET"])
    @oauth2_required
    async def protected_endpoint(request):
        user = get_current_user(request)
        return JSONResponse({"user": user.email})
"""

import os
import logging
import jwt
import httpx
import secrets
import hashlib
import base64
import json
import redis
from datetime import datetime, timedelta
from functools import wraps
from typing import Optional, Dict, Any
from starlette.responses import JSONResponse
from starlette.requests import Request

logger = logging.getLogger(__name__)


# ============================================================================
# Configuration
# ============================================================================

class AuthConfig:
    """Salesforce OAuth2 configuration - set via environment variables"""
    
    # Salesforce OAuth2 Settings
    SALESFORCE_INSTANCE_URL = os.getenv("SALESFORCE_INSTANCE_URL", "")
    SALESFORCE_CLIENT_ID = os.getenv("SALESFORCE_CLIENT_ID", "")
    SALESFORCE_CLIENT_SECRET = os.getenv("SALESFORCE_CLIENT_SECRET", "")
    
    # Server URL (for OAuth2 redirect)
    SERVER_URL = os.getenv("SERVER_URL", "http://localhost:8000")
    
    # Salesforce OAuth2 endpoints
    @property
    def AUTHORIZATION_URL(self):
        if self.SALESFORCE_INSTANCE_URL:
            return f"{self.SALESFORCE_INSTANCE_URL}/services/oauth2/authorize"
        return ""
    
    @property
    def TOKEN_URL(self):
        if self.SALESFORCE_INSTANCE_URL:
            return f"{self.SALESFORCE_INSTANCE_URL}/services/oauth2/token"
        return ""
    
    @property
    def USERINFO_URL(self):
        if self.SALESFORCE_INSTANCE_URL:
            return f"{self.SALESFORCE_INSTANCE_URL}/services/oauth2/userinfo"
        return ""
    
    @property
    def REDIRECT_URI(self):
        return f"{self.SERVER_URL}/oauth/callback"
    
    # JWT Settings
    JWT_SECRET = os.getenv("JWT_SECRET", "your-secret-key-change-this")
    JWT_ALGORITHM = "HS256"
    ACCESS_TOKEN_EXPIRATION_HOURS = int(os.getenv("ACCESS_TOKEN_EXPIRATION_HOURS", "24"))
    
    def is_enabled(self) -> bool:
        """
        Check if Salesforce OAuth2 is properly configured.
        Now only requires SALESFORCE_INSTANCE_URL since ChatGPT can provide credentials.
        """
        return bool(
            self.SALESFORCE_INSTANCE_URL and
            self.JWT_SECRET
        )


config = AuthConfig()


# ============================================================================
# OAuth2 State Storage (Redis)
# ============================================================================

# Always initialize in-memory dictionaries for fallback
oauth_states = {}  # state -> {created_at, used, code_verifier}
authorization_codes = {}  # code -> {username, expires_at, redirect_uri}
registered_clients = {}  # client_id -> {client metadata} (DCR)

# Initialize Redis client
try:
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")
    
    # Heroku Redis uses SSL, configure with proper SSL settings
    if redis_url.startswith("rediss://"):
        import ssl
        redis_client = redis.from_url(
            redis_url,
            decode_responses=True,
            ssl_cert_reqs=ssl.CERT_NONE  # Skip SSL verification for Heroku Redis
        )
    else:
        redis_client = redis.from_url(redis_url, decode_responses=True)
    
    redis_client.ping()  # Test connection
    REDIS_AVAILABLE = True
    logger.info("Redis connected successfully")
except Exception as e:
    logger.warning("Redis not available, falling back to in-memory storage: %s", e)
    REDIS_AVAILABLE = False


# ============================================================================
# User Model
# ============================================================================

class User:
    """User information from Salesforce"""
    
    def __init__(self, user_id: str, email: str, name: str, username: str = None):
        self.user_id = user_id
        self.email = email
        self.name = name
        self.username = username or email
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "email": self.email,
            "name": self.name,
            "username": self.username
        }
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "User":
        return cls(
            user_id=data["user_id"],
            email=data["email"],
            name=data["name"],
            username=data.get("username", data["email"])
        )


# ============================================================================
# Salesforce OAuth2 Functions
# ============================================================================

async def exchange_code_for_salesforce_token(
    code: str, 
    code_verifier: str = None,
    client_id: str = None,
    client_secret: str = None
) -> Optional[Dict[str, Any]]:
    """
    Exchange authorization code for Salesforce access token.
    
    Args:
        code: Authorization code from Salesforce
        code_verifier: PKCE code verifier (if PKCE was used)
        client_id: Salesforce Client ID (optional, defaults to config)
        client_secret: Salesforce Client Secret (optional, defaults to config)
    
    Returns:
        {
            "access_token": "...",
            "instance_url": "...",
            "id": "..."
        }
    """
    # Use provided credentials or fall back to config
    sf_client_id = client_id or config.SALESFORCE_CLIENT_ID
    sf_client_secret = client_secret or config.SALESFORCE_CLIENT_SECRET
    
    if not sf_client_id or not sf_client_secret:
        return None
    
    async with httpx.AsyncClient() as client:
        try:
            data = {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": sf_client_id,
                "client_secret": sf_client_secret,
                "redirect_uri": config.REDIRECT_URI
            }
            
            # Add code_verifier if using PKCE
            if code_verifier:
                data["code_verifier"] = code_verifier
            
            response = await client.post(
                config.TOKEN_URL,
                data=data,
                timeout=30.0
            )
            
            if response.status_code != 200:
                return None
            
            return response.json()
            
        except Exception:
            return None


async def get_salesforce_user_info(access_token: str) -> Optional[User]:
    """
    Get user information from Salesforce using access token.
    
    Returns User object or None if failed.
    """
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                config.USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=30.0
            )
            
            if response.status_code != 200:
                return None
            
            data = response.json()
            
            # Extract user info from Salesforce response
            user_id = data.get("user_id") or data.get("sub")
            email = data.get("email")
            name = data.get("name")
            username = data.get("preferred_username") or email
            
            if not user_id or not email:
                return None
            
            return User(
                user_id=user_id,
                email=email,
                name=name or email,
                username=username
            )
            
        except Exception:
            return None


# ============================================================================
# State Management
# ============================================================================

def generate_pkce_pair():
    """
    Generate PKCE code_verifier and code_challenge pair.
    
    Returns:
        (code_verifier, code_challenge)
    """
    # Generate code_verifier: random 43-128 character string
    code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode('utf-8').rstrip('=')
    
    # Generate code_challenge: SHA256 hash of code_verifier, base64url encoded
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode('utf-8')).digest()
    ).decode('utf-8').rstrip('=')
    
    return code_verifier, code_challenge


def create_oauth_state() -> tuple[str, str]:
    """
    Create a random state for CSRF protection and generate PKCE pair.
    
    Returns:
        (state, code_verifier)
    """
    state = secrets.token_urlsafe(32)
    code_verifier, code_challenge = generate_pkce_pair()
    
    state_data = {
        "created_at": datetime.utcnow().isoformat(),
        "used": False,
        "code_verifier": code_verifier
    }
    
    if REDIS_AVAILABLE:
        # Store in Redis with 10 minute expiry
        redis_client.setex(
            f"oauth_state:{state}",
            600,  # 10 minutes
            json.dumps(state_data)
        )
    else:
        state_data["created_at"] = datetime.utcnow()
        oauth_states[state] = state_data
    
    return state, code_verifier


def verify_oauth_state(state: str) -> tuple[bool, Optional[str]]:
    """
    Verify OAuth state and mark as used.
    
    Returns:
        (is_valid, code_verifier)
    """
    if REDIS_AVAILABLE:
        # Get from Redis
        key = f"oauth_state:{state}"
        state_json = redis_client.get(key)
        
        if not state_json:
            return False, None
        
        state_data = json.loads(state_json)
        
        # Check if already used
        if state_data["used"]:
            return False, None
        
        # Mark as used and update in Redis
        state_data["used"] = True
        # Keep existing TTL
        ttl = redis_client.ttl(key)
        if ttl > 0:
            redis_client.setex(key, ttl, json.dumps(state_data))
        
        code_verifier = state_data.get("code_verifier")
        return True, code_verifier
    else:
        # Fallback to in-memory
        if state not in oauth_states:
            return False, None
        
        state_data = oauth_states[state]
        
        # Check if already used
        if state_data["used"]:
            return False, None
        
        # Check if expired (10 minutes)
        if datetime.utcnow() > state_data["created_at"] + timedelta(minutes=10):
            del oauth_states[state]
            return False, None
        
        # Mark as used
        state_data["used"] = True
        code_verifier = state_data.get("code_verifier")
        
        return True, code_verifier


def create_authorization_code(
    user: User = None,
    redirect_uri: str = None,
    salesforce_code: str = None,
    code_verifier: str = None,
    client_id: str = None,
    client_code_challenge: str = None,
    client_code_challenge_method: str = "S256",
    resource: str = None,
) -> str:
    """
    Create authorization code for OAuth2 flow.

    Can store either:
    - Authenticated user (when SF token exchange already happened)
    - Salesforce code + code_verifier + client_id (to exchange later)

    When the MCP auth spec is used, also stores the client's PKCE
    code_challenge (for verification at the token endpoint) and the
    resource identifier (for the JWT audience claim).
    """
    code = secrets.token_urlsafe(32)
    code_data = {
        "expires_at": (datetime.utcnow() + timedelta(minutes=10)).isoformat(),
        "redirect_uri": redirect_uri,
    }

    if user:
        code_data["user"] = user.to_dict()
    if salesforce_code:
        code_data["salesforce_code"] = salesforce_code
    if code_verifier:
        code_data["code_verifier"] = code_verifier
    if client_id:
        code_data["client_id"] = client_id
    if client_code_challenge:
        code_data["client_code_challenge"] = client_code_challenge
        code_data["client_code_challenge_method"] = client_code_challenge_method
    if resource:
        code_data["resource"] = resource

    if REDIS_AVAILABLE:
        redis_client.setex(
            f"auth_code:{code}",
            600,
            json.dumps(code_data),
        )
    else:
        code_data["expires_at"] = datetime.utcnow() + timedelta(minutes=10)
        authorization_codes[code] = code_data

    return code


def verify_authorization_code(code: str, redirect_uri: str) -> Optional[Dict[str, Any]]:
    """
    Verify authorization code and return code data.
    
    Returns dict with:
    - user: User dict (if already authenticated)
    - salesforce_code: SF auth code (if needs exchange)
    - code_verifier: PKCE verifier (if needs exchange)
    """
    if REDIS_AVAILABLE:
        # Get from Redis
        key = f"auth_code:{code}"
        code_json = redis_client.get(key)
        
        if not code_json:
            return None
        
        code_data = json.loads(code_json)
        
        # Verify redirect URI matches
        if code_data.get("redirect_uri") != redirect_uri:
            return None
        
        # Delete code after use (one-time use)
        redis_client.delete(key)
        
        return code_data
    else:
        # Fallback to in-memory
        if code not in authorization_codes:
            return None
        
        code_data = authorization_codes[code]
        
        # Check if expired
        if datetime.utcnow() > code_data["expires_at"]:
            del authorization_codes[code]
            return None
        
        # Verify redirect URI matches
        if code_data.get("redirect_uri") != redirect_uri:
            return None
        
        # Delete code after use (one-time use)
        del authorization_codes[code]
        
        return code_data


# ============================================================================
# JWT Token Management
# ============================================================================

def create_access_token(user: User, audience: str = None) -> str:
    """Create JWT access token (stateless, no storage needed)."""
    payload = {
        "user": user.to_dict(),
        "exp": datetime.utcnow() + timedelta(hours=config.ACCESS_TOKEN_EXPIRATION_HOURS),
        "iat": datetime.utcnow(),
        "token_type": "access_token",
    }
    if audience:
        payload["aud"] = audience
    token = jwt.encode(payload, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM)
    return token


def verify_access_token(token: str, expected_audience: str = None) -> Optional[User]:
    """Verify JWT access token and return user (stateless verification).

    When *expected_audience* is provided the ``aud`` claim in the token must
    match.  Tokens issued without an ``aud`` claim are accepted when no
    audience check is requested.
    """
    try:
        decode_opts: dict = {}
        if expected_audience:
            decode_opts["audience"] = expected_audience
        else:
            decode_opts["options"] = {"verify_aud": False}
        payload = jwt.decode(
            token,
            config.JWT_SECRET,
            algorithms=[config.JWT_ALGORITHM],
            **decode_opts,
        )
        return User.from_dict(payload["user"])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def extract_token_from_request(request: Request) -> Optional[str]:
    """Extract access token from request (header or cookie)"""
    # Try Authorization header
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:]
    
    # Try cookie
    return request.cookies.get("access_token")


# ============================================================================
# Authentication Decorator
# ============================================================================

def oauth2_required(func):
    """Decorator to require OAuth2 authentication"""
    @wraps(func)
    async def wrapper(request: Request, *args, **kwargs):
        token = extract_token_from_request(request)
        
        if not token:
            return JSONResponse(
                content={
                    "error": "Authentication required",
                    "message": "Please provide a valid access token in Authorization header"
                },
                status_code=401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="API"'
                }
            )
        
        user = verify_access_token(token)
        
        if not user:
            return JSONResponse(
                content={
                    "error": "Invalid or expired token",
                    "message": "Token is invalid or has expired"
                },
                status_code=401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="API" error="invalid_token"'
                }
            )
        
        # Store user in request state
        request.state.user = user
        
        return await func(request, *args, **kwargs)
    
    return wrapper


def get_current_user(request: Request) -> Optional[User]:
    """Get current authenticated user from request"""
    return getattr(request.state, "user", None)


# ============================================================================
# Helper Functions
# ============================================================================

def is_auth_enabled() -> bool:
    """Check if Salesforce OAuth2 is properly configured"""
    return config.is_enabled()


def get_salesforce_authorization_url(state: str, code_challenge: str, client_id: str = None) -> str:
    """
    Get Salesforce authorization URL with PKCE.
    
    Args:
        state: OAuth state for CSRF protection
        code_challenge: PKCE code challenge
        client_id: Salesforce Client ID (optional, uses config if not provided)
    
    Returns:
        Full Salesforce authorization URL
    """
    # Use provided client_id or fall back to config
    sf_client_id = client_id or config.SALESFORCE_CLIENT_ID
    
    if not sf_client_id:
        raise ValueError("Salesforce Client ID is required")
    
    # URL encode the redirect_uri properly
    from urllib.parse import quote
    
    params = {
        "response_type": "code",
        "client_id": sf_client_id,
        "redirect_uri": config.REDIRECT_URI,
        "state": state,
        "scope": "openid email profile",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256"
    }
    
    query = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
    full_url = f"{config.AUTHORIZATION_URL}?{query}"
    
    logger.debug("Redirecting to Salesforce: authorization_url=%s, client_id=%s, redirect_uri=%s",
                 config.AUTHORIZATION_URL, sf_client_id, config.REDIRECT_URI)
    logger.debug("Full Salesforce authorization URL: %s", full_url)
    
    return full_url


# ============================================================================
# Dynamic Client Registration (DCR)
# ============================================================================

def register_client(client_metadata: dict) -> dict:
    """
    Register a new OAuth2 client via Dynamic Client Registration (RFC 7591).
    ChatGPT calls this to obtain a client_id before starting the OAuth flow.
    """
    client_id = secrets.token_urlsafe(24)
    client_id_issued_at = int(datetime.utcnow().timestamp())

    registration = {
        "client_id": client_id,
        "client_id_issued_at": client_id_issued_at,
        "client_name": client_metadata.get("client_name", ""),
        "redirect_uris": client_metadata.get("redirect_uris", []),
        "grant_types": client_metadata.get("grant_types", ["authorization_code"]),
        "response_types": client_metadata.get("response_types", ["code"]),
        "token_endpoint_auth_method": client_metadata.get(
            "token_endpoint_auth_method", "none"
        ),
        "scope": client_metadata.get("scope", "openid email profile"),
    }

    if REDIS_AVAILABLE:
        redis_client.set(f"dcr_client:{client_id}", json.dumps(registration))
    else:
        registered_clients[client_id] = registration

    return registration


def get_registered_client(client_id: str) -> Optional[dict]:
    """Retrieve a DCR-registered client by client_id."""
    if REDIS_AVAILABLE:
        raw = redis_client.get(f"dcr_client:{client_id}")
        if raw:
            return json.loads(raw)
        return None
    return registered_clients.get(client_id)


def verify_code_challenge(
    code_verifier: str, code_challenge: str, method: str = "S256"
) -> bool:
    """Verify a PKCE code_verifier against the stored code_challenge."""
    if method == "S256":
        computed = (
            base64.urlsafe_b64encode(
                hashlib.sha256(code_verifier.encode("utf-8")).digest()
            )
            .decode("utf-8")
            .rstrip("=")
        )
        return computed == code_challenge
    if method == "plain":
        return code_verifier == code_challenge
    return False


def cleanup_expired_tokens():
    """Clean up expired OAuth states and authorization codes (in-memory only)"""
    # Redis cleanup happens automatically via TTL
    if REDIS_AVAILABLE:
        return
    
    now = datetime.utcnow(datetime.UTC)
    
    # Clean OAuth states (in-memory fallback only)
    expired_states = [
        state for state, data in oauth_states.items()
        if now > data["created_at"] + timedelta(minutes=10)
    ]
    for state in expired_states:
        del oauth_states[state]
    
    # Clean authorization codes (in-memory fallback only)
    expired_codes = [
        code for code, data in authorization_codes.items()
        if now > data["expires_at"]
    ]
    for code in expired_codes:
        del authorization_codes[code]
    
    # Note: JWT access tokens are stateless and don't need cleanup
