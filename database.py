# database.py - MongoDB database for users and conversations
# This module defines a Database class that provides methods to create and retrieve users and conversations.
# It uses pymongo to interact with a MongoDB database, and includes error handling and logging


from typing import Optional, Dict, List
import logging
import re
from datetime import datetime, timedelta, timezone

import certifi
from pymongo import MongoClient, ASCENDING
from pymongo.errors import DuplicateKeyError, OperationFailure

from config import Config

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
)
_PHONE_RE = re.compile(
    r"\b(?:\+?\d{1,3}[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}\b",
)
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
# 13–19 digit sequences (cards / long account numbers); allow separators
_LONG_DIGITS_RE = re.compile(
    r"\b(?:\d[-\s.]?){12,19}\d\b",
)

# Public help lines, kept in saved chats so they can still be read and tapped later
_HELP_LINES = (
    "800-799-7233",  # National Domestic Violence Hotline
    "800-787-3224",  # National Domestic Violence Hotline (TTY)
    "800-656-4673",  # RAINN, sexual assault
    "888-373-7888",  # National Human Trafficking Hotline
    "800-388-2227",  # National Foundation for Credit Counseling
)
_HELP_LINE_RE = re.compile(
    r"((?<!\d)(?:\+?1[-.\s\u2010-\u2013]?)?(?:"
    + "|".join(
        r"\(?{}\)?[-.\s\u2010-\u2013]{{1,2}}{}[-.\s\u2010-\u2013]{}".format(*n.split("-"))
        for n in _HELP_LINES
    )
    + r")(?!\d))"
)


def _mask_pii_in_text(text: str) -> str:
    """Redact common PII patterns in message bodies before persistence, except help lines."""
    if not text or not isinstance(text, str):
        return text
    # Splitting on a capturing group puts the help lines at the odd positions
    parts = _HELP_LINE_RE.split(text)
    return "".join(p if i % 2 else _mask_pii(p) for i, p in enumerate(parts))


def _mask_pii(text: str) -> str:
    redacted = _EMAIL_RE.sub("[redacted]", text)
    redacted = _PHONE_RE.sub("[redacted]", redacted)
    redacted = _SSN_RE.sub("[redacted]", redacted)
    redacted = _LONG_DIGITS_RE.sub("[redacted]", redacted)
    return redacted


class _InMemoryCollection:
    """Fallback local JSON-persisted Mongo-like collection when Atlas IP whitelist blocks local dev."""

    def __init__(self, name: str, file_path: str = ".local_dev_db.json"):
        self.name = name
        self.file_path = file_path
        self._docs: List[Dict] = self._load()

    def _load(self) -> List[Dict]:
        import json
        import os
        if not os.path.exists(self.file_path):
            return []
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get(self.name, [])
        except Exception:
            return []

    def _save(self):
        import json
        import os
        data = {}
        if os.path.exists(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data[self.name] = self._docs
        try:
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump(data, f, default=str, indent=2)
        except Exception:
            pass

    def index_information(self) -> Dict:
        return {}

    def create_index(self, *args, **kwargs):
        return "in_memory_idx"

    def insert_one(self, doc: Dict):
        copy_doc = dict(doc)
        copy_doc.setdefault("_id", len(self._docs) + 1)
        self._docs.append(copy_doc)
        self._save()
        return copy_doc

    def find_one(self, query: Dict) -> Optional[Dict]:
        for d in self._docs:
            if self._matches(d, query):
                return dict(d)
        return None

    def update_one(self, query: Dict, update: Dict, upsert: bool = False):
        for d in self._docs:
            if self._matches(d, query):
                if "$set" in update:
                    d.update(update["$set"])
                self._save()
                return
        if upsert:
            new_doc = {}
            for k, v in query.items():
                if not k.startswith("$"):
                    new_doc[k] = v
            if "$set" in update:
                new_doc.update(update["$set"])
            self.insert_one(new_doc)

    def delete_one(self, query: Dict):
        for i, d in enumerate(self._docs):
            if self._matches(d, query):
                self._docs.pop(i)
                self._save()
                return

    def delete_many(self, query: Dict):
        class _Res:
            deleted_count = 0
        return _Res()

    def _matches(self, doc: Dict, query: Dict) -> bool:
        for k, v in query.items():
            if k == "$or" and isinstance(v, list):
                if any(self._matches(doc, sub) for sub in v):
                    continue
                return False
            if isinstance(v, dict) and "$regex" in v:
                pattern = v["$regex"]
                flags = re.I if "i" in v.get("$options", "") else 0
                if not re.match(pattern, str(doc.get(k, "")), flags):
                    return False
            elif doc.get(k) != v:
                return False
        return True


class Database:
    """MongoDB database for users and conversations"""

    def __init__(
        self,
        mongo_uri: str,
        db_name: str = "creating_wings",
        max_conversation_messages: Optional[int] = None,
    ):
        client_kwargs = {"serverSelectionTimeoutMS": 5000}
        try:
            client_kwargs["tlsCAFile"] = certifi.where()
        except Exception:
            pass

        self.client = MongoClient(mongo_uri, **client_kwargs)
        self.db = self.client[db_name]
        self.users = self.db["users"]
        self.conversations = self.db["chats"]
        self.max_conversation_messages = (
            max_conversation_messages
            if max_conversation_messages is not None
            else Config.CONVERSATION_MAX_MESSAGES
        )
        self.init_db()

    def init_db(self):
        """Initialize collections and indexes"""
        try:
            self._ensure_index(self.users, "auth0_sub", unique=True)
            self._ensure_index(self.users, "email", unique=True)

            self._ensure_index(self.conversations, "auth0_sub", unique=True)
            self._ensure_index(self.conversations, "updatedAt")

            if not Config.DISABLE_CONSOLE_LOGS:
                logger.info("MongoDB initialized")
        except Exception as e:
            if Config.is_production():
                raise
            logger.warning(
                "MongoDB Atlas unreachable (%s) — falling back to in-memory dev store so local backend works offline/without IP whitelist.",
                type(e).__name__,
            )
            self.users = _InMemoryCollection("users")
            self.conversations = _InMemoryCollection("chats")

    def _ensure_index(self, collection, field: str, unique: bool = False):
        index_name = f"{field}_1"
        existing = collection.index_information().get(index_name)

        if existing:
            existing_unique = bool(existing.get("unique"))
            if existing_unique == unique:
                return

            logger.warning(
                "Index %s.%s already exists with unique=%s; expected unique=%s. "
                "Leaving existing index unchanged.",
                collection.name,
                index_name,
                existing_unique,
                unique,
            )
            return

        collection.create_index([(field, ASCENDING)], unique=unique)

    def _serialize_user(self, doc: Optional[Dict]) -> Optional[Dict]:
        if not doc:
            return None
        result = {k: v for k, v in doc.items() if k != "_id"}
        return result

    def create_user(self, name: str, email: str) -> Optional[str]:
        try:
            auth0_sub = f"legacy:{email}"
            self.users.insert_one({
                "auth0_sub": auth0_sub,
                "email": email,
                "fullName": name,
                "location": "Unknown, Unknown",
                "maritalStatus": None,
                "householdIncomeRange": None,
                "educationLevel": None,
                "employmentStatus": None,
                "acceptedTerms": True,
                "is18OrOlder": True,
            })
            return auth0_sub
        except DuplicateKeyError:
            logger.error("User create failed: duplicate email or auth0_sub")
            return None
        except Exception as e:
            logger.error("Error creating user: %s", type(e).__name__)
            return None

    def get_user(self, user_id: str) -> Optional[Dict]:
        try:
            return self.get_user_by_auth0_sub(user_id)
        except Exception as e:
            logger.error("Error getting user: %s", type(e).__name__)
            return None

    def get_user_by_email(self, email: str) -> Optional[Dict]:
        try:
            return self._serialize_user(self.users.find_one({"email": email}))
        except Exception as e:
            logger.error("Error getting user by email: %s", type(e).__name__)
            return None

    def _to_chat_schema_messages(self, messages: List[Dict]) -> List[Dict]:
        """Keep only the most recent turns; text is redacted for storage."""
        cap = max(1, self.max_conversation_messages)
        schema_messages = []
        for item in messages[-cap:]:
            timestamp = item.get("timestamp")
            if not isinstance(timestamp, datetime):
                timestamp = datetime.now(timezone.utc)
            raw = item.get("message") or item.get("content", "") or ""
            body = _mask_pii_in_text(str(raw))
            schema_messages.append({
                "role": item.get("role"),
                "message": body,
                "timestamp": timestamp,
            })
        return schema_messages

    def store_conversation(self, auth0_sub: str, conversation_id: str, messages: List[Dict]):
        try:
            now = datetime.now(timezone.utc)
            trimmed = self._to_chat_schema_messages(messages)
            self.conversations.update_one(
                {"auth0_sub": auth0_sub},
                {
                    "$set": {
                        "auth0_sub": auth0_sub,
                        # Omit conversation_id: Atlas (or other) JSON Schema on `chats` may use
                        # additionalProperties:false without this field; session id stays client-side.
                        "messages": trimmed,
                        "updatedAt": now,
                    },
                },
                upsert=True,
            )
            return True
        except Exception as e:
            if isinstance(e, OperationFailure):
                logger.error(
                    "Error storing conversation: %s code=%s details=%s",
                    type(e).__name__,
                    e.code,
                    e.details,
                )
            else:
                logger.error(
                    "Error storing conversation: %s: %s",
                    type(e).__name__,
                    e,
                )
            return False

    def get_conversation(self, auth0_sub: str, conversation_id: str) -> Optional[List[Dict]]:
        try:
            doc = self.conversations.find_one({"auth0_sub": auth0_sub})
            if not doc:
                return None
            return [
                {
                    "role": item.get("role"),
                    "content": item.get("message", ""),
                    "timestamp": item.get("timestamp"),
                }
                for item in doc.get("messages", [])
            ]
        except Exception as e:
            logger.error("Error getting conversation: %s", type(e).__name__)
            return None

    def get_risk_state(self, auth0_sub: str) -> Optional[Dict]:
        try:
            doc = self.conversations.find_one({"auth0_sub": auth0_sub})
            if not doc:
                return None
            return doc.get("risk_state")
        except Exception:
            return None

    def store_risk_state(self, auth0_sub: str, risk_state: Dict):
        try:
            self.conversations.update_one(
                {"auth0_sub": auth0_sub},
                {"$set": {"risk_state": risk_state}},
                upsert=True,
            )
        except Exception:
            pass

    def clear_conversation(self, auth0_sub: str, conversation_id: str):
        try:
            self.conversations.delete_one({"auth0_sub": auth0_sub})
            return True
        except Exception as e:
            logger.error("Error clearing conversation: %s", type(e).__name__)
            return False

    def delete_user(self, auth0_sub: str) -> bool:
        """Permanently delete a user and all of their conversation data."""
        try:
            self.conversations.delete_many({"auth0_sub": auth0_sub})
            result = self.users.delete_one({"auth0_sub": auth0_sub})
            return result.deleted_count > 0
        except Exception as e:
            logger.error("Error deleting user: %s", type(e).__name__)
            raise

    def cleanup_old_conversations(self, days: int = 1):
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            result = self.conversations.delete_many({"updatedAt": {"$lt": cutoff}})
            if not Config.DISABLE_CONSOLE_LOGS:
                logger.info("Cleaned up %s stale conversation documents", result.deleted_count)
            return result.deleted_count
        except Exception as e:
            logger.error("Error cleaning up conversations: %s", type(e).__name__)
            return 0

    def _find_user_for_auth0(self, auth0_sub: str, email: str) -> Optional[Dict]:
        """Match by Auth0 subject first, then email (case-insensitive)."""
        existing = self.users.find_one({"auth0_sub": auth0_sub})
        if existing:
            return existing
        if not email:
            return None
        return self.users.find_one(
            {"email": {"$regex": f"^{re.escape(email.strip())}$", "$options": "i"}}
        )

    def create_or_update_user_from_auth0(
        self,
        auth0_sub: str,
        name: str,
        email: str,
        income_range: Optional[str] = None,
        employment_status: Optional[str] = None,
        marital_status: Optional[str] = None,
        education: Optional[str] = None,
        location: Optional[str] = None,
        accepted_terms: bool = True,
        is_18_or_older: bool = True,
    ) -> Optional[str]:
        updates = {
            "auth0_sub": auth0_sub,
            "email": email.strip() if email else email,
            "fullName": name or "",
            "location": location or "Unknown, Unknown",
            "acceptedTerms": bool(accepted_terms),
            "is18OrOlder": bool(is_18_or_older),
        }
        # Omit null optional fields — Atlas JSON Schema often rejects explicit nulls
        if marital_status is not None:
            updates["maritalStatus"] = marital_status
        if income_range is not None:
            updates["householdIncomeRange"] = income_range
        if education is not None:
            updates["educationLevel"] = education
        if employment_status is not None:
            updates["employmentStatus"] = employment_status

        def _upsert_existing(existing: Dict) -> Optional[str]:
            self.users.update_one({"_id": existing["_id"]}, {"$set": updates})
            return auth0_sub

        try:
            existing = self._find_user_for_auth0(auth0_sub, email)
            if existing:
                return _upsert_existing(existing)

            self.users.insert_one(updates)
            return auth0_sub
        except DuplicateKeyError:
            logger.warning(
                "Auth0 user insert duplicate key; retrying upsert for sub=%s email=%s",
                auth0_sub,
                email,
            )
            try:
                existing = self._find_user_for_auth0(auth0_sub, email)
                if existing:
                    return _upsert_existing(existing)
                # Last resort: another doc may own this email or auth0_sub
                existing = self.users.find_one(
                    {"$or": [{"auth0_sub": auth0_sub}, {"email": updates["email"]}]}
                )
                if existing:
                    return _upsert_existing(existing)
            except Exception as retry_err:
                logger.error(
                    "Auth0 user upsert retry failed: %s: %s",
                    type(retry_err).__name__,
                    retry_err,
                )
            return None
        except OperationFailure as e:
            logger.error(
                "Auth0 user upsert MongoDB operation failed: code=%s details=%s",
                getattr(e, "code", None),
                getattr(e, "details", None),
            )
            return None
        except Exception as e:
            logger.error(
                "Error creating/updating user from Auth0: %s: %s",
                type(e).__name__,
                e,
            )
            return None

    def get_user_by_auth0_sub(self, auth0_sub: str) -> Optional[Dict]:
        try:
            return self._serialize_user(self.users.find_one({"auth0_sub": auth0_sub}))
        except Exception as e:
            logger.error("Error getting user by auth0_sub: %s", type(e).__name__)
            return None
