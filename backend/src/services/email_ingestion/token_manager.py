"""
Advanced Gmail Token Management System

This module provides comprehensive token management to minimize Gmail authentication issues:
1. Automatic token refresh before expiration
2. Proactive token validation
3. Graceful error handling with retry mechanisms
4. Token health monitoring
5. Automatic re-authentication when needed
"""

import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

from src.services.email_ingestion.credential_store import GMAIL_SCOPES, TOKEN_URI, credential_store
from src.utils.logger import get_logger

logger = get_logger(__name__)


# Google's codes for credentials it will keep rejecting. Anything else, such as a
# gateway error page, may work on the next try.
REJECTED_CODES = {"invalid_grant", "invalid_client", "invalid_scope"}


def _oauth_error_code(error: RefreshError) -> str:
    """The OAuth error code, from the response body or the "code: description" message."""
    data = error.args[1] if len(error.args) > 1 else None
    if isinstance(data, dict):
        return str(data.get("error"))
    return str(error.args[0]).split(":", 1)[0] if error.args else ""


class TokenManager:
    """Advanced token management for Gmail authentication"""
    
    def __init__(self, account_id: str = "primary"):
        self.account_id = account_id
        self.token_cache = {}
        self.last_refresh_time = {}
        self.refresh_threshold = 300  # Refresh 5 minutes before expiration
        
    def _get_token_info(self) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Get token information for the account"""
        stored = credential_store.get(self.account_id)
        if stored is None:
            return None, None, None
        return stored.refresh_token, stored.client_id, stored.client_secret
    
    def _create_credentials(self, access_token: Optional[str] = None) -> Credentials:
        """Create credentials object"""
        refresh_token, client_id, client_secret = self._get_token_info()
        
        return Credentials(
            token=access_token,
            refresh_token=refresh_token,
            client_id=client_id,
            client_secret=client_secret,
            token_uri=TOKEN_URI,
            scopes=GMAIL_SCOPES,
        )
    
    def _record_refresh_error(self, credentials: Credentials, error: RefreshError) -> None:
        """Flag the connection if Google rejected the token that is still current."""
        rejected = not error.retryable and _oauth_error_code(error) in REJECTED_CODES
        if not rejected or not self._is_current(credentials):
            return
        credential_store.mark_needs_reconnect(self.account_id, str(error.args[0]))

    def _record_refresh_success(self, credentials: Credentials) -> None:
        """Clear the flag once the current token works again."""
        if self._is_current(credentials):
            credential_store.mark_connected(self.account_id)

    def _is_current(self, credentials: Credentials) -> bool:
        """Whether these are still the slot's token and client."""
        stored = credential_store.get(self.account_id)
        return stored is not None and (stored.refresh_token, stored.client_id) == (
            credentials.refresh_token, credentials.client_id
        )
    
    def _is_token_expired(self, credentials: Credentials) -> bool:
        """Check if token is missing, expired or will expire soon"""
        if not credentials.token:
            return True
        if not credentials.expired:
            # Check if token will expire within the threshold
            if credentials.expiry:
                time_until_expiry = credentials.expiry - datetime.utcnow()
                return time_until_expiry.total_seconds() < self.refresh_threshold
            return False
        return True
    
    def _refresh_token_proactively(self, credentials: Credentials) -> bool:
        """Proactively refresh token before it expires"""
        try:
            if self._is_token_expired(credentials):
                logger.info(f"Proactively refreshing token for {self.account_id} account")
                credentials.refresh(Request())
                self._record_refresh_success(credentials)
                self.last_refresh_time[self.account_id] = time.time()
                logger.info(f"Token refreshed successfully for {self.account_id} account")
                return True
            return True
        except RefreshError as e:
            self._record_refresh_error(credentials, e)
            logger.error(f"Failed to refresh token for {self.account_id}", exc_info=True)
            return False
        except Exception:
            logger.error(f"Unexpected error refreshing token for {self.account_id}", exc_info=True)
            return False
    
    def get_valid_credentials(self) -> Optional[Credentials]:
        """Get valid credentials, refreshing if necessary"""
        try:
            credentials = self._create_credentials()
            
            # Try to refresh proactively
            if not self._refresh_token_proactively(credentials):
                logger.error(f"Failed to get valid credentials for {self.account_id}")
                return None
            
            return credentials
            
        except Exception:
            logger.error(f"Error getting credentials for {self.account_id}", exc_info=True)
            return None
    
    def validate_token_health(self) -> Dict[str, any]:
        """Validate token health and return status information"""
        try:
            refresh_token, client_id, client_secret = self._get_token_info()
            
            if not refresh_token:
                return {
                    "status": "error",
                    "message": "No refresh token found",
                    "account": self.account_id,
                    "needs_reauth": True
                }
            
            credentials = self._create_credentials()
            
            # Test token by trying to refresh
            try:
                credentials.refresh(Request())
                self._record_refresh_success(credentials)
                return {
                    "status": "healthy",
                    "message": "Token is valid and working",
                    "account": self.account_id,
                    "expiry": credentials.expiry.isoformat() if credentials.expiry else None,
                    "needs_reauth": False
                }
            except RefreshError as e:
                self._record_refresh_error(credentials, e)
                return {
                    "status": "expired",
                    "message": f"Token refresh failed: {e}",
                    "account": self.account_id,
                    "needs_reauth": True
                }
                
        except Exception as e:
            return {
                "status": "error",
                "message": f"Token validation error: {e}",
                "account": self.account_id,
                "needs_reauth": True
            }
    
    def get_token_status_summary(self) -> str:
        """Get a human-readable token status summary"""
        health = self.validate_token_health()
        
        if health["status"] == "healthy":
            expiry_info = ""
            if health.get("expiry"):
                expiry = datetime.fromisoformat(health["expiry"])
                time_left = expiry - datetime.utcnow()
                expiry_info = f" (expires in {time_left})"
            return f"✅ {self.account_id.title()} account: Healthy{expiry_info}"
        elif health["status"] == "expired":
            return f"❌ {self.account_id.title()} account: Token expired - needs re-authentication"
        else:
            return f"⚠️ {self.account_id.title()} account: {health['message']}"

class TokenHealthMonitor:
    """Monitor token health across all accounts"""
    
    def __init__(self):
        self.primary_manager = TokenManager("primary")
        self.secondary_manager = TokenManager("secondary")
    
    def check_all_accounts(self) -> Dict[str, Dict[str, any]]:
        """Check health of all configured accounts"""
        results = {}
        
        # Check primary account
        results["primary"] = self.primary_manager.validate_token_health()
        
        # Check secondary account if configured
        if credential_store.is_connected("secondary"):
            results["secondary"] = self.secondary_manager.validate_token_health()
        
        return results
    
    def get_health_summary(self) -> str:
        """Get a summary of all account health"""
        results = self.check_all_accounts()
        
        summary_lines = ["🔐 Gmail Token Health Summary", "=" * 50]
        
        for account, health in results.items():
            manager = self.primary_manager if account == "primary" else self.secondary_manager
            summary_lines.append(manager.get_token_status_summary())
        
        # Overall status
        all_healthy = all(h["status"] == "healthy" for h in results.values())
        if all_healthy:
            summary_lines.append("\n✅ All accounts are healthy!")
        else:
            summary_lines.append("\n⚠️ Some accounts need attention")
        
        return "\n".join(summary_lines)
    
    def get_accounts_needing_reauth(self) -> List[str]:
        """Get list of accounts that need re-authentication"""
        results = self.check_all_accounts()
        return [account for account, health in results.items() if health.get("needs_reauth", False)]


# Convenience functions
def get_healthy_credentials(account_id: str = "primary") -> Optional[Credentials]:
    """Get healthy credentials for an account"""
    manager = TokenManager(account_id)
    return manager.get_valid_credentials()


def check_token_health(account_id: str = "primary") -> Dict[str, any]:
    """Check token health for an account"""
    manager = TokenManager(account_id)
    return manager.validate_token_health()


def get_all_accounts_health() -> str:
    """Get health summary for all accounts"""
    monitor = TokenHealthMonitor()
    return monitor.get_health_summary()
