"""
Auth0 token verification utilities for FastAPI
"""


"""
Frontend sends Auth0 access token
↓
Backend receives token
↓
Backend checks if token is real, not expired, signed by Auth0, and meant for your API
↓
If valid, backend trusts the user info inside the token
"""


import jwt      # PyJWT library for decoding and verifying JWT tokens
from jwt.exceptions import InvalidTokenError, ExpiredSignatureError, InvalidAudienceError, InvalidIssuerError
import requests # used to fetch Auth0 public keys
from typing import Optional, Dict
from fastapi import HTTPException, status
from functools import lru_cache
import logging
import time

from config import Config   # stores auth0 settings like AUTH0_DOMAIN, AUTH0_AUDIENCE, etc.

logger = logging.getLogger(__name__)    # set up logging for this module


def _require_auth0_config():
    if not Config.AUTH0_DOMAIN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Auth0 is not configured (set AUTH0_DOMAIN in .env). For local testing without login, use a guest session (POST /api/user/anonymous).",
        )


# Cache JWKS (JSON Web Key Set) for 1 hour
@lru_cache(maxsize=1)

# Cache the JWKS for 1 hour to avoid fetching it on every request
def get_jwks():
    """Fetch Auth0's public keys for token verification"""
    _require_auth0_config()
    jwks_url = f"https://{Config.AUTH0_DOMAIN}/.well-known/jwks.json"
    try:
        response = requests.get(jwks_url, timeout=10)
        response.raise_for_status()
        return response.json()
    except Exception as e:
        logger.error("Error fetching JWKS: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify authentication"
        )

# Auth0 rotates its signing keys, so an unknown key id triggers a re-fetch,
# at most once a minute so that bad tokens can't flood Auth0 with requests.
_JWKS_REFRESH_SECONDS = 60
_last_jwks_refresh = 0.0


def _refresh_jwks() -> Optional[Dict]:
    global _last_jwks_refresh
    now = time.monotonic()
    if _last_jwks_refresh and now - _last_jwks_refresh < _JWKS_REFRESH_SECONDS:
        return None
    _last_jwks_refresh = now
    get_jwks.cache_clear()
    return get_jwks()


# Extract the RSA key from JWKS that matches the token's kid, then verify the token's signature and claims
def get_rsa_key(token: str) -> Dict:
    """Get the RSA key from JWKS that matches the token"""
    jwks = get_jwks()
    try:
        unverified_header = jwt.get_unverified_header(token)
    except Exception as e:
        logger.error("Error decoding token header: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token format"
        )
    
    kid = unverified_header.get("kid")

    def find_key(key_set: Optional[Dict]) -> Dict:
        for key in (key_set or {}).get("keys", []):
            if kid and key["kid"] == kid:
                return {name: key[name] for name in ("kty", "kid", "use", "n", "e")}
        return {}

    rsa_key = find_key(jwks) or find_key(_refresh_jwks())
    
    if not rsa_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unable to find appropriate key"
        )
    
    return rsa_key

# Verify the token's signature and claims, and return the decoded payload (user info) if valid
def verify_token(token: str) -> Optional[Dict]:
    """
    Verify Auth0 JWT token and return user info
    
    Args:
        token: JWT token from Auth0
        
    Returns:
        Decoded token payload (user info)
        
    Raises:
        HTTPException if token is invalid
    """
    _require_auth0_config()
    try:
        # Remove 'Bearer ' prefix if present
        if token.startswith("Bearer "):
            token = token[7:]
        
        # Get RSA key
        rsa_key = get_rsa_key(token)
        
        # Construct public key from JWK
        # PyJWT 2.x uses cryptography library directly
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.backends import default_backend
        import base64
        
        # Decode base64url-encoded values
        def base64url_decode(value):
            # Add padding if needed
            padding = 4 - len(value) % 4
            if padding != 4:
                value += '=' * padding
            return base64.urlsafe_b64decode(value)
        
        n_bytes = base64url_decode(rsa_key['n'])
        e_bytes = base64url_decode(rsa_key['e'])
        
        # Convert to integers
        n = int.from_bytes(n_bytes, 'big')
        e = int.from_bytes(e_bytes, 'big')
        
        # Create RSA public key
        public_key = rsa.RSAPublicNumbers(e, n).public_key(default_backend())
        
        # Verify and decode token
        issuer = f"https://{Config.AUTH0_DOMAIN}/"
        decode_opts = {"verify_signature": True, "verify_iss": True}
        if Config.AUTH0_AUDIENCE:
            payload = jwt.decode(
                token,
                public_key,
                algorithms=["RS256"],
                audience=Config.AUTH0_AUDIENCE,
                issuer=issuer,
                options=decode_opts,
            )
        else:
            decode_opts["verify_aud"] = False
            payload = jwt.decode(
                token,
                public_key,
                algorithms=["RS256"],
                issuer=issuer,
                options=decode_opts,
            )

        return payload
        
    except HTTPException:
        raise
    except ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired"
        )
    except (InvalidAudienceError, InvalidIssuerError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token claims (check AUTH0_AUDIENCE matches your API and SPA)",
        )
    except Exception as e:
        logger.error("Token verification error: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token"
        )



# FastAPI dependency to get current user from token
def get_current_user(token: Optional[str] = None) -> Dict:
    """
    Extract and verify user from Authorization header
    
    This will be used as a dependency in FastAPI routes
    """
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header missing",
            headers={"WWW-Authenticate": "Bearer"}
        )
    
    payload = verify_token(token)
    return payload



def get_verified_profile(authorization: str, auth0_sub: str) -> Dict:
    """
    Ask Auth0 for the email of the user this access token belongs to.

    Access tokens for our API don't carry the email, so it is read from Auth0's
    /userinfo endpoint rather than trusted from the client.
    """
    unavailable = HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Unable to confirm your email with the sign-in service. Please try again.",
    )
    token = authorization[7:] if authorization.startswith("Bearer ") else authorization
    try:
        response = requests.get(
            f"https://{Config.AUTH0_DOMAIN}/userinfo",
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        profile = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError) as e:
        logger.error("Auth0 userinfo error: %s", type(e).__name__)
        raise unavailable

    if profile is None:
        logger.error("Auth0 userinfo failed: status=%s", response.status_code)
        if response.status_code in (401, 403):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Please sign in again.",
            )
        raise unavailable
    if profile.get("sub") != auth0_sub or not profile.get("email"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your sign-in did not include an email address.",
        )
    return {
        "email": profile["email"],
        "email_verified": profile.get("email_verified") is True,
    }


def auth0_management_is_configured() -> bool:
    return bool(Config.AUTH0_DOMAIN and Config.AUTH0_CLIENT_ID and Config.AUTH0_CLIENT_SECRET)


def delete_auth0_user(auth0_sub: str) -> bool:
    """
    Delete a user from Auth0 via the Management API (removes the Google-linked identity).

    Returns True if deleted (or already gone), False if not configured or the call failed.
    """
    if not auth0_management_is_configured():
        return False

    from urllib.parse import quote

    base_url = f"https://{Config.AUTH0_DOMAIN}"
    try:
        token_resp = requests.post(
            f"{base_url}/oauth/token",
            json={
                "grant_type": "client_credentials",
                "client_id": Config.AUTH0_CLIENT_ID,
                "client_secret": Config.AUTH0_CLIENT_SECRET,
                "audience": f"{base_url}/api/v2/",
            },
            timeout=10,
        )
        token_resp.raise_for_status()
        mgmt_token = token_resp.json()["access_token"]

        delete_resp = requests.delete(
            f"{base_url}/api/v2/users/{quote(auth0_sub, safe='')}",
            headers={"Authorization": f"Bearer {mgmt_token}"},
            timeout=10,
        )
        # Auth0 returns 204 on success; 404 means the user is already gone
        if delete_resp.status_code in (200, 204, 404):
            return True
        logger.error("Auth0 user delete failed: status=%s", delete_resp.status_code)
        return False
    except Exception as e:
        logger.error("Auth0 user delete error: %s", type(e).__name__)
        return False
