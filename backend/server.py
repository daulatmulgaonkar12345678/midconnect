# =============================================================================
# SSOT: All database fields use camelCase. NEVER use snake_case in Mongo keys.
# Database Schema: firebaseUid, accountStatus, isAdmin, isActive, profile.*, gst.*
# =============================================================================

from fastapi import FastAPI, APIRouter, HTTPException, Depends, Query, Body, File, UploadFile, Form, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, EmailStr, field_validator, model_validator, Field
from typing import Optional, List, Dict, Any, Literal
from enum import Enum
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from bson import ObjectId
import math
import base64
import re
import asyncio
from pymongo.errors import DuplicateKeyError
import firebase_admin
from firebase_admin import credentials, auth as firebase_auth
from pymongo.errors import PyMongoError
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import uuid
import time
import json
from contextvars import ContextVar
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from PIL import Image
import io

# Load environment variables from .env file
load_dotenv()

# Import services for clean architecture
from services.listing_service import ListingService
from services.product_identity_service import ProductIdentityService

# ================== IMAGE UPLOAD CONFIGURATION ==================

ALLOWED_IMAGE_TYPES = {
    'image/jpeg': 'JPEG',
    'image/png': 'PNG', 
    'image/webp': 'WEBP'
}

# File size limits in bytes
IMAGE_SIZE_LIMITS = {
    'category': 1 * 1024 * 1024,  # 1 MB
    'product': 3 * 1024 * 1024,   # 3 MB input (will be compressed)
}

MAX_IMAGES_PER_PRODUCT = 5
MAX_IMAGES_PER_CATEGORY = 2

# Max dimensions for resize
MAX_IMAGE_DIMENSION = 1600  # Updated to spec
MIN_IMAGE_DIMENSION = 600   # Minimum requirement

# Compression targets
TARGET_IMAGE_SIZE_MIN = 100 * 1024   # 100 KB
TARGET_IMAGE_SIZE_MAX = 300 * 1024   # 300 KB


def validate_and_process_image(
    file_content: bytes,
    file_type: str,
    max_size: int,
    context: str = "image"
) -> tuple[bytes, str]:
    """
    Validate and sanitize an uploaded image.
    
    Security measures:
    1. Check MIME type against whitelist
    2. Verify file size
    3. Actually decode image with PIL (detects fake/malicious files)
    4. Resize if needed
    5. Re-encode to sanitized format
    
    Returns: (processed_image_bytes, format)
    Raises: HTTPException on validation failure
    """
    # 1. Check MIME type
    if file_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid image type: {file_type}. Allowed: JPEG, PNG, WEBP"
        )
    
    # 2. Check file size
    if len(file_content) > max_size:
        max_mb = max_size / (1024 * 1024)
        raise HTTPException(
            status_code=400,
            detail=f"Image too large. Maximum size: {max_mb:.1f} MB"
        )
    
    # 3. Try to open with PIL - this validates it's a real image
    try:
        img = Image.open(io.BytesIO(file_content))
        img.verify()  # Verify it's not corrupted
        
        # Re-open after verify (verify closes the file)
        img = Image.open(io.BytesIO(file_content))
    except Exception as e:
        logger.warning(f"Image validation failed for {context}: {str(e)}")
        raise HTTPException(
            status_code=400,
            detail="Invalid or corrupted image file"
        )
    
    # 4. Convert RGBA to RGB if needed (for JPEG output)
    if img.mode in ('RGBA', 'LA', 'P'):
        # Create white background
        background = Image.new('RGB', img.size, (255, 255, 255))
        if img.mode == 'P':
            img = img.convert('RGBA')
        background.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
        img = background
    elif img.mode != 'RGB':
        img = img.convert('RGB')
    
    # 5. Resize if too large
    width, height = img.size
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        ratio = min(MAX_IMAGE_DIMENSION / width, MAX_IMAGE_DIMENSION / height)
        new_size = (int(width * ratio), int(height * ratio))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    
    # 6. Re-encode as JPEG (sanitized output)
    output = io.BytesIO()
    img.save(output, format='JPEG', quality=85, optimize=True)
    output.seek(0)
    
    return output.getvalue(), 'image/jpeg'


def image_to_data_url(image_bytes: bytes, mime_type: str = 'image/jpeg') -> str:
    """Convert image bytes to base64 data URL for storage"""
    b64 = base64.b64encode(image_bytes).decode('utf-8')
    return f"data:{mime_type};base64,{b64}"


def compress_image_to_target(
    img: Image.Image,
    target_min: int = TARGET_IMAGE_SIZE_MIN,
    target_max: int = TARGET_IMAGE_SIZE_MAX,
    output_format: str = 'WEBP'
) -> tuple[bytes, str]:
    """
    Compress image to target size range with optimal quality.
    
    Strategy:
    1. Start at high quality (90)
    2. Gradually reduce quality until target size reached
    3. Never over-compress (min quality = 40)
    4. Reject if cannot reach target without severe degradation
    
    Returns: (compressed_bytes, mime_type)
    Raises: HTTPException if compression impossible
    """
    # Strip EXIF metadata for security (GPS, device info)
    # Create new image without EXIF
    data = list(img.getdata())
    img_no_exif = Image.new(img.mode, img.size)
    img_no_exif.putdata(data)
    img = img_no_exif
    
    # Try compression at decreasing quality levels
    quality_levels = [90, 85, 80, 75, 70, 65, 60, 55, 50, 45, 40]
    
    for quality in quality_levels:
        output = io.BytesIO()
        
        if output_format == 'WEBP':
            img.save(output, format='WEBP', quality=quality, method=4)
            mime = 'image/webp'
        else:
            img.save(output, format='JPEG', quality=quality, optimize=True)
            mime = 'image/jpeg'
        
        size = output.tell()
        
        # Check if within target range
        if size <= target_max:
            output.seek(0)
            logger.info(f"Image compressed: quality={quality}, size={size/1024:.1f}KB")
            return output.getvalue(), mime
    
    # If we get here, even lowest quality is too large
    # This shouldn't happen with proper resizing, but handle it
    raise HTTPException(
        status_code=400,
        detail="Image cannot be compressed to acceptable quality. Please use a smaller image."
    )


def validate_and_process_product_image(
    file_content: bytes,
    file_type: str
) -> tuple[bytes, str]:
    """
    Full pipeline for product image upload:
    1. Validate MIME type & file header
    2. Verify image integrity
    3. Check minimum dimensions
    4. Resize to max dimensions
    5. Strip EXIF metadata
    6. Compress to target size (WEBP)
    
    Returns: (processed_bytes, mime_type)
    Raises: HTTPException on validation failure
    """
    max_size = IMAGE_SIZE_LIMITS['product']
    
    # 1. Check MIME type
    if file_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid image type: {file_type}. Allowed: JPEG, PNG, WEBP"
        )
    
    # 2. Check file size (input limit)
    if len(file_content) > max_size:
        raise HTTPException(
            status_code=400,
            detail=f"Image too large. Maximum upload size: {max_size / (1024*1024):.0f} MB"
        )
    
    # 3. Validate image integrity with PIL
    try:
        img = Image.open(io.BytesIO(file_content))
        img.verify()
        img = Image.open(io.BytesIO(file_content))  # Re-open after verify
    except Exception as e:
        logger.warning(f"Product image validation failed: {str(e)}")
        raise HTTPException(
            status_code=400,
            detail="Invalid or corrupted image file"
        )
    
    # 4. Check minimum dimensions
    width, height = img.size
    if width < MIN_IMAGE_DIMENSION or height < MIN_IMAGE_DIMENSION:
        raise HTTPException(
            status_code=400,
            detail=f"Image too small. Minimum dimensions: {MIN_IMAGE_DIMENSION}x{MIN_IMAGE_DIMENSION} pixels"
        )
    
    # 5. Convert to RGB if needed
    if img.mode in ('RGBA', 'LA', 'P'):
        background = Image.new('RGB', img.size, (255, 255, 255))
        if img.mode == 'P':
            img = img.convert('RGBA')
        background.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
        img = background
    elif img.mode != 'RGB':
        img = img.convert('RGB')
    
    # 6. Resize if too large (maintain aspect ratio)
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        ratio = min(MAX_IMAGE_DIMENSION / width, MAX_IMAGE_DIMENSION / height)
        new_size = (int(width * ratio), int(height * ratio))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
        logger.info(f"Image resized from {width}x{height} to {new_size[0]}x{new_size[1]}")
    
    # 7. Compress to target size
    compressed_bytes, mime_type = compress_image_to_target(img)
    
    return compressed_bytes, mime_type

# ================== STRUCTURED LOGGING ==================

class StructuredLogger:
    """JSON-structured logging for observability"""
    
    def __init__(self, name: str):
        self.logger = logging.getLogger(name)
        self.logger.setLevel(logging.INFO)
        
        # Remove existing handlers
        self.logger.handlers = []
        
        # Add console handler with JSON format
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(message)s'))
        self.logger.addHandler(handler)
    
    def _log(self, level: str, event: str, **kwargs):
        """Log structured JSON message"""
        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "event": event,
            **kwargs
        }
        
        # Add request context if available
        try:
            ctx = request_context.get()
            if ctx:
                log_entry["request_id"] = ctx.request_id
                if ctx.user_id:
                    log_entry["user_id"] = ctx.user_id
        except LookupError:
            pass
        
        if level == "ERROR":
            self.logger.error(json.dumps(log_entry))
        elif level == "WARNING":
            self.logger.warning(json.dumps(log_entry))
        elif level == "DEBUG":
            self.logger.debug(json.dumps(log_entry))
        else:
            self.logger.info(json.dumps(log_entry))
    
    def info(self, event: str, **kwargs):
        self._log("INFO", event, **kwargs)
    
    def error(self, event: str, **kwargs):
        self._log("ERROR", event, **kwargs)
    
    def warning(self, event: str, **kwargs):
        self._log("WARNING", event, **kwargs)
    
    def debug(self, event: str, **kwargs):
        self._log("DEBUG", event, **kwargs)

# Basic logging for startup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("server")
structured_logger = StructuredLogger("api")

# ================== ENV & LOGGING ==================


# port = os.getenv("PORT", "10000")
# logger.info(f"🚀 Starting server on port {port}")
# ================== REQUEST CONTEXT ==================

@dataclass
class RequestContext:
    """Context for the current request"""
    request_id: str
    user_id: Optional[str] = None
    endpoint: Optional[str] = None
    method: Optional[str] = None
    start_time: float = field(default_factory=time.time)

# Context variable for request-scoped data
request_context: ContextVar[Optional[RequestContext]] = ContextVar('request_context', default=None)

def get_request_id() -> Optional[str]:
    """Get current request ID from context"""
    ctx = request_context.get()
    return ctx.request_id if ctx else None

def set_user_id(user_id: str):
    """Set user ID in current request context"""
    ctx = request_context.get()
    if ctx:
        ctx.user_id = user_id

# ================== METRICS TRACKING ==================

@dataclass
class MetricsCollector:
    """Simple metrics collector for observability"""
    
    # Request counts by endpoint and status
    request_counts: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    error_counts: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    latency_sums: Dict[str, float] = field(default_factory=lambda: defaultdict(float))
    
    # Auth metrics
    auth_failures: int = 0
    auth_successes: int = 0
    
    # Rate limit metrics
    rate_limit_hits: int = 0
    
    # Database metrics
    db_errors: int = 0
    
    def record_request(self, endpoint: str, status_code: int, latency_ms: float):
        """Record a completed request"""
        key = f"{endpoint}:{status_code // 100}xx"
        self.request_counts[key] += 1
        self.latency_sums[endpoint] = self.latency_sums.get(endpoint, 0) + latency_ms
        
        if status_code >= 400:
            error_key = f"{status_code}"
            self.error_counts[error_key] += 1
    
    def record_auth_failure(self, reason: str):
        """Record an authentication failure"""
        self.auth_failures += 1
        structured_logger.warning("auth_failure", reason=reason)
    
    def record_auth_success(self, user_id: str):
        """Record a successful authentication"""
        self.auth_successes += 1
    
    def record_rate_limit(self, endpoint: str, ip: str):
        """Record a rate limit hit"""
        self.rate_limit_hits += 1
        structured_logger.warning("rate_limit_exceeded", endpoint=endpoint, ip=ip)
    
    def record_db_error(self, operation: str, error: str):
        """Record a database error"""
        self.db_errors += 1
        structured_logger.error("db_error", operation=operation, error=error)
    
    def get_summary(self) -> Dict:
        """Get metrics summary"""
        return {
            "requests": dict(self.request_counts),
            "errors_by_status": dict(self.error_counts),
            "auth": {
                "successes": self.auth_successes,
                "failures": self.auth_failures
            },
            "rate_limit_hits": self.rate_limit_hits,
            "db_errors": self.db_errors
        }

# Global metrics collector
metrics = MetricsCollector()

# ================== FIREBASE INIT (ENV SAFE) ==================

firebase_initialized = False
firebase_json = os.getenv("FIREBASE_SERVICE_ACCOUNT")

if firebase_json:
    try:
        cred_dict = json.loads(firebase_json)
        cred = credentials.Certificate(cred_dict)
        firebase_admin.initialize_app(cred)
        firebase_initialized = True
        logger.info("✅ Firebase Admin initialized via env")
    except Exception as e:
        logger.error(f"❌ Firebase init failed: {e}")
else:
    logger.warning("⚠️ Firebase not configured — auth disabled")
_raw_mongo_url = os.getenv("MONGO_URL")
MONGO_URL = _raw_mongo_url.strip() if _raw_mongo_url else None


# Also sanitize DB_NAME just in case
_raw_db_name = os.getenv("DB_NAME", "b2b_marketplace")  # Default to b2b_marketplace
DB_NAME = _raw_db_name.strip()

# NOTE: Motor (3.7.1) resolves its asyncio event loop LAZILY at the first
# operation (motor.core.MotorCoreBase.io_loop), not at construction, so an
# import-time client still binds to the loop that actually serves requests.
# Import-time creation is required: the ~30 module-level router factories
# below capture `db` eagerly (e.g. create_seller_router(db, ...) ->
# ProductVariantService(db).productVariants). `client = None` keeps shutdown
# safe when Mongo is not configured. Tests must keep one shared TestClient
# (one portal loop) per app so the client is never bound to two loops.
db = None
client = None
mongo_connected = False
_seo_refresh_worker = None  # SEORefreshWorker, one per process (services/seo_refresh_worker.py)
_seo_reconciler_scheduler = None  # SEOReconcilerScheduler (services/seo_refresh_reconciler.py)
_seo_reconciler_start_task = None  # asyncio.Task that starts the scheduler after the delay
# Outcome of the startup creation of the seo_refresh_jobs indexes (see
# initialize_seo_refresh_queue_indexes). None until that task has run.
_seo_refresh_index_status = None  # Dict from SEORefreshQueue.initialize_indexes()
# Lifecycle coordination (created on the serving loop, see _seo_reconciler_lifecycle):
#   * the lock serialises start() against stop(), so the scheduler can never be
#     stopped while its own start() coroutine is still initialising it;
#   * the event is set once when shutdown begins and is never cleared inside a
#     lifecycle, so a start that wakes up afterwards creates nothing.
_seo_reconciler_lifecycle_lock = None  # asyncio.Lock
_seo_reconciler_shutdown = None  # asyncio.Event

if not MONGO_URL:
    logger.error("❌ MONGO_URL environment variable is missing")
else:
    # Log sanitization for debugging (without exposing the actual URL)
    if _raw_mongo_url != MONGO_URL:
        logger.warning("⚠️ MONGO_URL had trailing/leading whitespace - sanitized")
    
    # Log the database name being used
    logger.info(f"📊 Connecting to database: {DB_NAME}")
    
    try:
        client = AsyncIOMotorClient(
            MONGO_URL,
            serverSelectionTimeoutMS=5000
        )
        db = client[DB_NAME]
        mongo_connected = True
        logger.info(f"✅ MongoDB client initialized - Database: {DB_NAME}")
    except Exception as e:
        logger.error(f"❌ MongoDB init failed: {e}")

# ================== RATE LIMITER ==================

limiter = Limiter(key_func=get_remote_address)

# ==================== ENUMS & VALIDATORS ==================

class AccountStatus(str, Enum):
    """Valid account statuses"""
    ACTIVE = "active"
    DELETED = "deleted"
    ARCHIVED = "archived"

class SubscriptionPlan(str, Enum):
    """Valid subscription plans - Single Source of Truth"""
    FREE = "free"
    STANDARD = "standard"
    PRO = "pro"
    ENTERPRISE = "enterprise"

# ================== SUBSCRIPTION SYSTEM UTILITIES ==================
# 
# SINGLE SOURCE OF TRUTH: 
# - Subscription status is stored in users.subscription object
# - inquiries_used is NEVER stored - always calculated from inquiries collection
# - This prevents data corruption and ensures accurate counts
#

# Subscription plan configurations
SUBSCRIPTION_PLANS = {
    "free": {
        "name": "Free",
        "inquiryLimit": 5,
        "canExpire": False,
    },
    "standard": {
        "name": "Standard",
        "inquiryLimit": -1,
        "canExpire": True,
    },
    "pro": {
        "name": "Pro",
        "inquiryLimit": -1,
        "priceQuarterly": 999,
        "canExpire": True,
    },
    "enterprise": {
        "name": "Enterprise",
        "inquiryLimit": -1,
        "canExpire": True,
    }
}

def make_timezone_aware(dt) -> datetime:
    """
    Convert offset-naive datetime to timezone-aware (UTC).
    MongoDB stores datetimes without timezone info, so we need this for comparisons.
    
    Args:
        dt: datetime object (naive or aware) or ISO string
        
    Returns:
        Timezone-aware datetime in UTC, or None if conversion fails
    """
    if dt is None:
        return None

    # Handle string dates (ISO 8601, including a trailing 'Z')
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace('Z', '+00:00'))
        except ValueError:
            return None

    if not isinstance(dt, datetime):
        return None

    # Naive values (as MongoDB returns them) are assumed to be UTC
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=timezone.utc)

    # Aware values are normalised to UTC
    return dt.astimezone(timezone.utc)

def get_subscription_status(subscription: dict) -> str:
    """
    Calculate subscription status from user's subscription object.
    
    Logic:
    - If plan is 'trial' or 'pro' AND today <= end_date: return 'unlimited'
    - If plan is 'free': return 'limited'
    - Otherwise: return 'expired'
    
    NEVER store or retrieve inquiries_used - calculate dynamically.
    """
    if not subscription:
        return "limited"  # Default to free tier
    
    plan = subscription.get("plan", "free")
    end_date = subscription.get("endDate")
    active = subscription.get("active", False)
    
    # Free plan - always limited
    if plan == "free":
        return "limited"
    
    # Trial or Pro - check if still valid
    if plan in ["standard", "pro", "enterprise"]:
        if not end_date:
            return "expired"
        
        # Use helper to convert to timezone-aware datetime
        end_date = make_timezone_aware(end_date)
        if end_date is None:
            return "expired"
        
        if end_date > datetime.now(timezone.utc):
            return "unlimited"
        else:
            return "expired"
    
    return "limited"

async def count_accepted_inquiries_this_month(db, seller_id: str) -> int:
    """
    Count accepted inquiries for a seller in the current month.
    
    This is the SINGLE SOURCE OF TRUTH for inquiry usage.
    NEVER store this count - always calculate it.
    
    SSOT POLICY: seller_id in inquiries is ObjectId.
    """
    now = datetime.now(timezone.utc)
    month_start = datetime(now.year, now.month, 1)
    
    # SSOT: Convert seller_id to ObjectId for query
    seller_oid = ObjectId(seller_id) if isinstance(seller_id, str) else seller_id
    
    count = await db.inquiries.count_documents({
        "sellerId": seller_oid,
        "status": "accepted",
        "acceptedAt": {"$gte": month_start}
    })
    
    return count

def check_can_accept_inquiry(subscription: dict, accepted_count: int) -> dict:
    """
    Check if seller can accept an inquiry based on subscription.
    
    Returns:
        {
            "canAccept": bool,
            "reason": str (if cannot accept),
            "limit": int (-1 for unlimited),
            "used": int
        }
    """
    status = get_subscription_status(subscription)
    plan = subscription.get("plan", "free") if subscription else "free"
    limit = SUBSCRIPTION_PLANS.get(plan, {}).get("inquiryLimit", 5)
    
    if status == "unlimited":
        return {
            "canAccept": True,
            "reason": None,
            "limit": -1,
            "used": accepted_count
        }
    
    if status == "expired":
        return {
            "canAccept": False,
            "reason": "subscriptionExpired",
            "limit": 0,
            "used": accepted_count,
            "message": "Your subscription has expired. Please renew to accept inquiries."
        }
    
    # Limited (free tier)
    if accepted_count >= limit:
        return {
            "canAccept": False,
            "reason": "limitReached",
            "limit": limit,
            "used": accepted_count,
            "message": f"You've reached your monthly limit of {limit} inquiry acceptances. Upgrade to Pro for unlimited access."
        }
    
    return {
        "canAccept": True,
        "reason": None,
        "limit": limit,
        "used": accepted_count
    }

class SellerRole(str, Enum):
    """Valid seller roles"""
    MANUFACTURER = "Manufacturer"
    DEALER = "Dealer"
    DISTRIBUTOR = "Distributor"
    TRADER = "Trader"

class GSTStatus(str, Enum):
    """Valid GST verification statuses"""
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"

class CapacityTimeBasis(str, Enum):
    """Valid time basis for capacity"""
    DAY = "day"
    WEEK = "week"
    MONTH = "month"

class SpecFieldType(str, Enum):
    """Valid specification field types"""
    DROPDOWN = "dropdown"
    NUMBER = "number"
    TEXT = "text"
    RANGE = "range"

# Pagination limits
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20

# ================== REQUEST SANITIZATION HELPERS ==================

# Fields that must NEVER be accepted from frontend
SYSTEM_FIELDS = frozenset([
    '_id', 'id',
    'createdAt', 'created_at',
    'updatedAt', 'updated_at', 
    'createdBy', 'created_by',
    'userId', 'user_id',  # Must come from auth token
    'sellerId', 'seller_id',  # Must come from auth token for seller actions
    'adminId', 'admin_id',  # Must come from auth token
    'buyerId', 'buyer_id',  # Must come from auth token
])

# Fields that only admins can modify
ADMIN_ONLY_FIELDS = frozenset([
    'roles', 'isAdmin', 'is_admin',
    'subscription', 'canLogin', 'can_login',
    'accountStatus', 'accountStatus',
    'isActive', 'isActive'  # For users collection
])

def sanitize_request_body(data: dict, allowed_fields: set = None, is_admin: bool = False) -> dict:
    """
    Remove system-generated fields from request body.
    
    Args:
        data: Request body dictionary
        allowed_fields: Optional set of explicitly allowed fields
        is_admin: If True, allow admin-only fields
    
    Returns:
        Sanitized dictionary
    """
    if not isinstance(data, dict):
        return data
    
    sanitized = {}
    
    for key, value in data.items():
        # Always remove system fields
        if key in SYSTEM_FIELDS:
            continue
        
        # Remove admin-only fields for non-admins
        if not is_admin and key in ADMIN_ONLY_FIELDS:
            continue
        
        # If allowed_fields specified, only include those
        if allowed_fields and key not in allowed_fields:
            continue
        
        # Recursively sanitize nested dicts
        if isinstance(value, dict):
            sanitized[key] = sanitize_request_body(value, is_admin=is_admin)
        else:
            sanitized[key] = value
    
    return sanitized

def generate_system_fields(user_id: ObjectId = None) -> dict:
    """
    Generate system fields for document creation.
    
    Args:
        user_id: ObjectId of the user creating the document
    
    Returns:
        Dictionary with system fields
    """
    now = datetime.now(timezone.utc)
    fields = {
        'createdAt': now,
        'updatedAt': now
    }
    if user_id:
        fields['createdBy'] = user_id
    return fields

def generate_update_fields() -> dict:
    """
    Generate fields for document updates.
    
    Returns:
        Dictionary with updatedAt timestamp
    """
    return {
        'updatedAt': datetime.now(timezone.utc)
    }

def safe_object_id(value: str, field_name: str = "id") -> ObjectId:
    """
    Safely convert string to ObjectId with proper error handling.
    
    Args:
        value: String value to convert
        field_name: Name of the field (for error messages)
    
    Returns:
        ObjectId
    
    Raises:
        HTTPException with 400 status if invalid
    """
    if isinstance(value, ObjectId):
        return value
    
    try:
        return ObjectId(value)
    except Exception:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name} format: must be a valid ObjectId"
        )

def safe_int(value, field_name: str = "value", default: int = None) -> int:
    """
    Safely convert value to integer.
    
    Args:
        value: Value to convert
        field_name: Name of the field (for error messages)
        default: Default value if conversion fails (None raises error)
    
    Returns:
        Integer value
    
    Raises:
        HTTPException with 400 status if invalid and no default
    """
    if value is None:
        if default is not None:
            return default
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} is required"
        )
    
    try:
        return int(value)
    except (ValueError, TypeError):
        if default is not None:
            return default
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field_name}: must be an integer"
        )

def safe_bool(value, default: bool = False) -> bool:
    """
    Safely convert value to boolean.
    
    Args:
        value: Value to convert
        default: Default value if None
    
    Returns:
        Boolean value
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ('true', '1', 'yes')
    return bool(value)

# ================== STANDARDIZED ERROR RESPONSES ==================

class APIError:
    """Standardized API error factory"""
    
    @staticmethod
    def validation_error(field: str, message: str, code: str = "VALIDATION_ERROR"):
        """Return consistent validation error"""
        raise HTTPException(
            status_code=422,
            detail={
                "error_code": code,
                "field": field,
                "message": message
            }
        )
    
    @staticmethod
    def not_found(resource: str, resource_id: str = None):
        """Return consistent not found error"""
        detail = f"{resource} not found"
        if resource_id:
            detail = f"{resource} with ID '{resource_id}' not found"
        raise HTTPException(
            status_code=404,
            detail={
                "error_code": "NOT_FOUND",
                "resource": resource,
                "message": detail
            }
        )
    
    @staticmethod
    def conflict(message: str, field: str = None):
        """Return consistent conflict error (duplicate, etc.)"""
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "CONFLICT",
                "field": field,
                "message": message
            }
        )
    
    @staticmethod
    def transaction_failed(operation: str, details: str = None):
        """Return consistent transaction failure error"""
        raise HTTPException(
            status_code=500,
            detail={
                "error_code": "TRANSACTION_FAILED",
                "operation": operation,
                "message": f"Transaction failed during {operation}. Changes have been rolled back.",
                "details": details
            }
        )

# ================== MONGODB SERIALIZATION UTILITIES ==================

from bson import ObjectId
from datetime import datetime


def serialize_mongo_doc(data):
    """
    Fully safe MongoDB serializer.
    Handles:
    - dict
    - list
    - nested dict
    - nested list
    - ObjectId
    - datetime
    """

    if data is None:
        return None

    if isinstance(data, ObjectId):
        return str(data)

    if isinstance(data, datetime):
        return data.isoformat()

    if isinstance(data, list):
        return [serialize_mongo_doc(item) for item in data]

    if isinstance(data, dict):
        return {key: serialize_mongo_doc(value) for key, value in data.items()}

    return data


def success_response(data: dict) -> dict:
    """
    ENTERPRISE STANDARD: Wrap all responses with serialization.
    Use this for EVERY endpoint return to prevent ObjectId serialization crashes.
    
    Example:
        return success_response({"listing": listing, "product": product})
    """
    return serialize_mongo_doc(data)


# ================== QUERY VALIDATION HELPERS ==================

def validate_object_id(id_str: str, field_name: str = "id") -> ObjectId:
    """Validate and convert string to ObjectId"""
    if not id_str:
        APIError.validation_error(field_name, f"{field_name} is required")
    try:
        return ObjectId(id_str)
    except Exception:
        APIError.validation_error(field_name, f"Invalid {field_name} format. Expected 24-character hex string.")

def validate_pagination(skip: int, limit: int) -> tuple:
    """Validate and sanitize pagination parameters"""
    if skip < 0:
        skip = 0
    if limit < 1:
        limit = DEFAULT_PAGE_SIZE
    if limit > MAX_PAGE_SIZE:
        limit = MAX_PAGE_SIZE
    return skip, limit

def sanitize_sort_field(field: str, allowed_fields: List[str]) -> str:
    """Validate sort field against allowed list to prevent injection"""
    if not field:
        return allowed_fields[0] if allowed_fields else "_id"
    if field.lstrip("-") not in allowed_fields:
        return allowed_fields[0] if allowed_fields else "_id"
    return field

def sanitize_search_query(query: str, max_length: int = 200) -> str:
    """Sanitize search query to prevent regex injection"""
    if not query:
        return ""
    # Remove regex special characters that could cause ReDoS
    sanitized = re.sub(r'[.*+?^${}()|[\]\\]', '', query)
    return sanitized[:max_length].strip()

# ================== TRANSACTION HELPERS ==================

async def execute_with_transaction(operations: list, operation_name: str):
    """
    Execute multiple database operations in a transaction.
    Rolls back all changes if any operation fails.
    
    Note: MongoDB transactions require a replica set.
    For standalone MongoDB, we use best-effort ordering with manual rollback.
    """
    # Check if we're using a replica set (transactions require replica set)
    try:
        # Try to start a session (works with replica set)
        async with await client.start_session() as session:
            async with session.start_transaction():
                results = []
                for op_func in operations:
                    result = await op_func(session)
                    results.append(result)
                return results
    except Exception as e:
        # Fallback for standalone MongoDB - execute sequentially
        # Log warning that transactions aren't available
        logger.warning(f"Transaction not available (standalone MongoDB): {e}. Using sequential execution.")
        
        completed_ops = []
        try:
            for i, op_func in enumerate(operations):
                result = await op_func(None)
                completed_ops.append((i, result))
            return [r for _, r in completed_ops]
        except Exception as inner_e:
            # Log the failure
            logger.error(f"Operation {operation_name} failed at step {len(completed_ops)}: {inner_e}")
            # For critical operations, we should have compensating transactions
            # This is logged for manual intervention if needed
            raise HTTPException(
                status_code=500,
                detail={
                    "error_code": "OPERATION_FAILED",
                    "operation": operation_name,
                    "completedSteps": len(completed_ops),
                    "message": f"Operation failed. {len(completed_ops)} steps completed before failure.",
                    "requiresReview": len(completed_ops) > 0
                }
            )

# ================== FASTAPI APP ==================

app = FastAPI(
    title="B2B Marketplace API",
    version="1.0.0"
)

# Admin accounts that must not hold platform-admin access even when both the
# trusted Firebase claim and the database ``isAdmin`` flag are present.
ADMIN_BLOCKED_ACCOUNT_STATUSES = frozenset(
    {"suspended", "disabled", "banned", "deleted", "archived", "deactivated"}
)

# ================== CORS CONFIGURATION ==================
#
# CORS EXPLANATION FOR THIS APPLICATION:
# =====================================
#
# 1. WHY `allow_credentials=False`:
#    - This app uses Firebase ID tokens via the `Authorization` header
#    - NO cookies are used for authentication
#    - `allow_credentials=True` is ONLY needed when:
#      a) Browser sends cookies/HTTP auth automatically
#      b) You need `withCredentials: true` in fetch/XMLHttpRequest
#    - Setting `allow_credentials=True` with `allow_origins=["*"]` is 
#      actually INVALID per CORS spec (browser ignores it)
#    - Keeping it `True` is misleading and suggests cookie-based auth
#
# 2. WHY `allow_origins=["*"]` is SAFE for mobile:
#    - Expo/React Native apps make direct HTTP calls (not browser XHR)
#    - Mobile apps don't have an "origin" - CORS is browser-only
#    - Security is enforced by Firebase token validation, not CORS
#    - CORS is ONLY a browser security feature, not API security
#
# 3. ENVIRONMENT-AWARE STRATEGY:
#    - Development: Allow all origins for testing flexibility
#    - Production: Can restrict to known web domains if web clients added
#    - Mobile apps are unaffected by origin restrictions
#

# Environment detection
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()
DEBUG = os.getenv("DEBUG", "false").lower() == "true"
IS_PRODUCTION = ENVIRONMENT == "production" and not DEBUG

# Define allowed origins for web clients (when needed)
PRODUCTION_WEB_ORIGINS = [
    "https://midconnect-ten.vercel.app",
    "https://midconnect.vercel.app",
    "https://udyogconnect.in",
    "https://www.udyogconnect.in"
    # Add other production web domains here
]

# Development origins for local testing
DEVELOPMENT_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
]


def get_cors_origins():
    """
    Returns CORS origins based on environment.
    
    CRITICAL FIX: 
    - When allow_credentials=True, browsers REJECT wildcard origins ["*"]
    - Must always return explicit list of allowed origins
    
    Mobile apps (Expo/React Native):
    - Always work regardless of this setting
    - They bypass CORS entirely (direct HTTP, not browser XHR)
    
    Web clients:
    - Need explicit origin list for credentials to work
    """
    # Check for environment variable first (for production flexibility)
    env_origins = os.environ.get("CORS_ORIGINS", "")
    if env_origins:
        return [o.strip() for o in env_origins.split(",") if o.strip()]
    
    # FIXED: Always return explicit origins (wildcard + credentials = browser reject)
    ALLOWED_ORIGINS = [
        # Production domains - UdyogConnect
        "https://www.udyogconnect.in",
        "https://udyogconnect.in",
        # Production domains - MidConnect legacy
        "https://midconnect-ten.vercel.app",
        "https://midconnect.vercel.app",
        "https://midconnect.onrender.com",
        # Vercel preview deployments pattern
        "https://midconnect-git-main.vercel.app",
        "https://midconnect-git-main-daulatmulgaonkargmailcoms-projects.vercel.app",
        "https://midconnect-e2kzxlgcq-daulatmulgaonkargmailcoms-projects.vercel.app",
        # Development
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:8001",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3001",
        # Emergent preview URLs
        "https://app.emergent.sh",
        "https://seo-scaling-hub.preview.emergentagent.com",
    ]
    
    # In both dev and prod, return explicit list (credentials require it)
    return ALLOWED_ORIGINS

app.add_middleware(
    CORSMiddleware,
    # Origins: MUST be explicit list when credentials=True
    allow_origins=get_cors_origins(),
    
    # CRITICAL: Set to True for web clients with credentials/tokens
    # We need this for proper preflight handling with Authorization headers
    allow_credentials=True,
    
    # Allow all HTTP methods (GET, POST, PUT, DELETE, PATCH, OPTIONS)
    allow_methods=["*"],
    
    # Allow all headers (including Authorization for Firebase tokens)
    allow_headers=["*"],
    
    # Expose custom headers to JavaScript clients
    expose_headers=["X-Request-ID"],
)


# ================== REQUEST LOGGING MIDDLEWARE ==================

class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Middleware for structured request logging"""
    
    async def dispatch(self, request: StarletteRequest, call_next):
        # Generate request ID
        request_id = str(uuid.uuid4())[:8]
        
        # Create request context
        ctx = RequestContext(
            request_id=request_id,
            endpoint=request.url.path,
            method=request.method
        )
        token = request_context.set(ctx)
        
        # Add request ID to response headers
        start_time = time.time()
        
        try:
            response = await call_next(request)
            
            # Calculate latency
            latency_ms = (time.time() - start_time) * 1000
            
            # Log request completion
            log_data = {
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "latency_ms": round(latency_ms, 2),
                "client_ip": request.client.host if request.client else "unknown"
            }
            
            # Add user_id if available
            if ctx.user_id:
                log_data["user_id"] = ctx.user_id
            
            # Log based on status code
            if response.status_code >= 500:
                structured_logger.error("request_completed", **log_data)
            elif response.status_code >= 400:
                structured_logger.warning("request_completed", **log_data)
            else:
                structured_logger.info("request_completed", **log_data)
            
            # Record metrics
            metrics.record_request(request.url.path, response.status_code, latency_ms)
            
            # Add request ID to response headers
            response.headers["X-Request-ID"] = request_id
            
            return response
            
        except Exception as e:
            latency_ms = (time.time() - start_time) * 1000
            structured_logger.error(
                "request_failed",
                request_id=request_id,
                method=request.method,
                path=request.url.path,
                error=str(e),
                latency_ms=round(latency_ms, 2)
            )
            raise
        finally:
            request_context.reset(token)

# Add middleware
app.add_middleware(RequestLoggingMiddleware)

# Add rate limiter exception handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

api_router = APIRouter(prefix="/api")
security = HTTPBearer(auto_error=False)


# ============== HELPER FUNCTIONS ==============

def serialize_doc(doc):
    """Convert MongoDB document to JSON-serializable dict"""
    if doc is None:
        return None
    if isinstance(doc, ObjectId):
        return str(doc)
    if isinstance(doc, datetime):
        return doc.isoformat()
    if isinstance(doc, list):
        return [serialize_doc(d) for d in doc]
    if isinstance(doc, dict):
        result = {}
        for key, value in doc.items():
            if isinstance(value, ObjectId):
                result[key] = str(value)
            elif isinstance(value, datetime):
                result[key] = value.isoformat()
            elif isinstance(value, dict):
                result[key] = serialize_doc(value)
            elif isinstance(value, list):
                result[key] = serialize_doc(value)
            else:
                result[key] = value
        return result
    return doc

def calculate_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two points in km using Haversine formula"""
    R = 6371  # Earth's radius in km
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    
    a = math.sin(delta_lat/2)**2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    
    return R * c


def generate_seller_slug(business_name: str) -> str:
    """
    Generate SEO-friendly seller slug from business name.
    
    Rules:
    - Convert to lowercase
    - Replace spaces with hyphens
    - Remove special characters
    - Max 90 characters
    
    Examples:
    - "ABC Industries" -> "abc-industries"
    - "Sharma Industrial Supplies" -> "sharma-industrial-supplies"
    - "R.K. Engineering & Co." -> "rk-engineering-co"
    """
    if not business_name:
        return ""
    
    # Convert to lowercase
    slug = business_name.lower().strip()
    
    # Remove special characters except spaces and hyphens
    slug = re.sub(r'[^a-z0-9\s-]', '', slug)
    
    # Replace multiple spaces/hyphens with single hyphen
    slug = re.sub(r'[\s-]+', '-', slug)
    
    # Remove leading/trailing hyphens
    slug = slug.strip('-')
    
    # Limit to 90 characters
    if len(slug) > 90:
        slug = slug[:90].rsplit('-', 1)[0]  # Don't cut in middle of word
    
    return slug

# ============== PYDANTIC MODELS ==============

class UserCreate(BaseModel):
    """SSOT: All fields use camelCase - LEGACY: For backward compatibility only"""
    email: EmailStr
    firebaseUid: str
    businessName: str
    phone: str
    city: str
    state: str
    pincode: str
    address: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    gstNumber: Optional[str] = None
    
    @field_validator('firebaseUid')
    @classmethod
    def validate_firebaseUid(cls, v):
        if not v or len(v) < 10:
            raise ValueError('Invalid Firebase UID')
        return v
    
    @field_validator('phone')
    @classmethod
    def validate_phone(cls, v):
        # Remove non-digits and validate
        digits = re.sub(r'\D', '', v)
        if len(digits) < 10 or len(digits) > 15:
            raise ValueError('Phone must be 10-15 digits')
        return digits
    
    @field_validator('pincode')
    @classmethod
    def validate_pincode(cls, v):
        if not re.match(r'^\d{6}$', v):
            raise ValueError('Pincode must be 6 digits')
        return v
    
    @field_validator('gstNumber')
    @classmethod
    def validate_gst(cls, v):
        if v:
            pattern = r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$'
            if not re.match(pattern, v.upper()):
                raise ValueError('Invalid GST number format')
            return v.upper()
        return v


class ProfileCompleteCreate(BaseModel):
    """
    PHASE 1 REGISTRATION: Profile completion after email verification
    
    Flow:
    1. Firebase user created, email verification sent
    2. User verifies email
    3. User selects role (buyer/seller) and completes profile
    4. This endpoint creates MongoDB user
    
    SSOT: All fields use camelCase
    """
    # Role selection - determines if GST is required
    role: Literal["buyer", "seller"]
    
    # Profile fields (required for both)
    businessName: str = Field(..., min_length=2, max_length=200)
    phone: str
    address: str = Field(..., min_length=5, max_length=500)
    city: str = Field(..., min_length=2, max_length=100)
    state: str = Field(..., min_length=2, max_length=100)
    pincode: str
    
    # GST - ONLY for sellers
    gstNumber: Optional[str] = None
    
    # NEW: Enterprise Establishment Year - ONLY for sellers
    # When was the company originally founded
    enterpriseEstablishmentYear: Optional[int] = None
    
    # NEW: Optional banner image for seller catalog page
    sellerBannerImage: Optional[str] = None
    
    model_config = {"extra": "forbid"}  # Reject unknown fields
    
    @field_validator('phone')
    @classmethod
    def validate_phone(cls, v):
        digits = re.sub(r'\D', '', v)
        if len(digits) < 10 or len(digits) > 15:
            raise ValueError('Phone must be 10-15 digits')
        return digits
    
    @field_validator('pincode')
    @classmethod
    def validate_pincode(cls, v):
        if not re.match(r'^\d{6}$', v):
            raise ValueError('Pincode must be 6 digits')
        return v
    
    @field_validator('gstNumber')
    @classmethod
    def validate_gst(cls, v):
        if v:
            pattern = r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$'
            if not re.match(pattern, v.upper()):
                raise ValueError('Invalid GST number format')
            return v.upper()
        return v
    
    @field_validator('enterpriseEstablishmentYear')
    @classmethod
    def validate_establishment_year(cls, v):
        if v is not None:
            current_year = datetime.now().year
            if v < 1800 or v > current_year:
                raise ValueError(f'Enterprise establishment year must be between 1800 and {current_year}')
        return v
    
    @field_validator('sellerBannerImage')
    @classmethod
    def validate_banner_image(cls, v):
        if v:
            # Validate Cloudinary URL format
            CLOUDINARY_CLOUD_NAME = 'dco24qmoq'
            valid_prefix = f'https://res.cloudinary.com/{CLOUDINARY_CLOUD_NAME}/'
            if not v.startswith(valid_prefix):
                raise ValueError('Banner image must be from Cloudinary')
        return v
    
    @model_validator(mode='after')
    def validate_seller_fields(self):
        """Seller MUST provide GST number and establishment year"""
        if self.role == "seller":
            if not self.gstNumber:
                raise ValueError('GST number is required for seller registration')
            if not self.enterpriseEstablishmentYear:
                raise ValueError('Enterprise establishment year is required for seller registration')
        return self

class InitialRegisterCreate(BaseModel):
    """
    NEW ARCHITECTURE: Create MongoDB user immediately after Firebase signup
    
    Flow:
    1. Firebase user created (frontend)
    2. Frontend calls this endpoint immediately
    3. MongoDB user created with isEmailVerified: false, status: pending
    4. User verifies email
    5. On next login, isEmailVerified syncs to true
    6. User completes profile to access protected features
    
    SSOT: All fields use camelCase
    """
    # These are all we need - the rest comes from Firebase token
    pass  # No additional fields needed - all from token


class UserUpdate(BaseModel):
    """SSOT: All fields use camelCase

    Verification state is deliberately absent: ``gstStatus``, ``gstDocument`` and
    ``ownerName`` belong to the admin GST workflow. A GSTIN may be submitted via
    ``gstNumber``; it is routed through ``services.gstin_service`` so a real change
    resets verification instead of letting the seller carry it across.
    """
    businessName: Optional[str] = None
    phone: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None
    address: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    gstNumber: Optional[str] = None
    ownerName: Optional[str] = None

class CategoryCreate(BaseModel):
    name: str
    description: Optional[str] = None
    icon: Optional[str] = None
    
    @field_validator('name')
    @classmethod
    def validate_name(cls, v):
        if not v or len(v.strip()) < 2:
            raise ValueError('Category name must be at least 2 characters')
        if len(v) > 100:
            raise ValueError('Category name must be less than 100 characters')
        return v.strip()

# Technical Specification Schema - Admin defined, vendor cannot edit
class TechnicalSpec(BaseModel):
    name: str  # e.g., "Phase", "Voltage Range"
    key: str  # e.g., "phase", "voltageRange"
    type: Literal["dropdown", "number", "text", "range"]
    options: Optional[List[str]] = None  # For dropdown type
    unit: Optional[str] = None  # e.g., "V", "HP", "kW"
    required: bool = True
    
    @model_validator(mode='after')
    def validate_dropdown_options(self):
        if self.type == "dropdown" and not self.options:
            raise ValueError('Dropdown type requires options list')
        return self

# Extended Product Model with hierarchy
class ProductCreate(BaseModel):
    """SSOT: All fields use camelCase"""
    categoryId: str = Field(..., description="Category ID (ObjectId string)")
    family: str = Field(..., min_length=2, description="Product Family - e.g., 'Electric Motor'")
    variant: str = Field(..., min_length=2, description="Product Variant - e.g., 'AC Motor'")
    name: str = Field(..., min_length=2, description="Full product name - e.g., 'Three Phase AC Motor'")
    description: Optional[str] = None
    unit: str = "pcs"  # Normalized unit
    standardParameters: List[str] = []  # Legacy - for backward compatibility
    specSchema: List[TechnicalSpec] = []  # Locked technical specifications
    
    @field_validator('categoryId')
    @classmethod
    def validate_category_id(cls, v):
        try:
            ObjectId(v)
        except:
            raise ValueError('Invalid categoryId format')
        return v
    
    @field_validator('name', 'family', 'variant')
    @classmethod
    def validate_required_strings(cls, v, info):
        if not v or len(v.strip()) < 2:
            raise ValueError(f'{info.field_name} must be at least 2 characters')
        return v.strip()

# Product Request - When vendor can't find a product
class ProductRequestCreate(BaseModel):
    """SSOT: All fields use camelCase"""
    categoryId: str = Field(..., description="Category ID")
    family: str = Field(..., min_length=2)
    variant: str = Field(..., min_length=2)
    productName: str = Field(..., min_length=2)
    technicalDetails: str = Field(..., min_length=10)
    supportingDocument: Optional[str] = None  # Base64 image/PDF


# Seller Product Creation - Secure model that EXCLUDES sellerId
# sellerId is NEVER accepted from request body - always from authenticated user
class SellerProductCreate(BaseModel):
    """
    ⚠️ DEPRECATED: Use ListingCreate instead.
    
    Model for sellers to create products.
    
    ARCHITECTURAL NOTE:
    - This model is DEPRECATED. Products should be created by ADMIN only.
    - Sellers should use ListingCreate to create listings for existing products.
    - Sellers provide: productId, images (mandatory), pricingTiers (mandatory), description
    - Price belongs to SELLER listing, NOT to product template.
    
    SECURITY: This model explicitly EXCLUDES sellerId field.
    The sellerId is ALWAYS taken from the authenticated user's token.
    
    SSOT: All fields use camelCase.
    """
    categoryId: str = Field(..., description="Category ID (ObjectId string)")
    family: str = Field(..., min_length=2, max_length=100, description="Product family")
    variant: str = Field(..., min_length=2, max_length=100, description="Product variant")
    name: str = Field(..., min_length=2, max_length=200, description="Product name")
    description: Optional[str] = Field(None, max_length=2000, description="Product description")
    unit: str = Field("pieces", description="Unit of measurement")
    price: float = Field(..., gt=0, description="DEPRECATED: Price belongs to listing, not product")
    stock: int = Field(0, ge=0, description="Available stock quantity")
    moq: int = Field(1, ge=1, description="Minimum order quantity")
    images: List[str] = Field(default_factory=list, max_length=10, description="Product image URLs")
    specifications: Dict[str, Any] = Field(default_factory=dict, description="Product specifications")
    
    model_config = {"extra": "forbid"}  # STRICT: Reject any extra fields like sellerId
    
    @field_validator('categoryId')
    @classmethod
    def validate_category_id(cls, v):
        try:
            ObjectId(v)
        except:
            raise ValueError('Invalid categoryId format - must be valid ObjectId')
        return v
    
    @field_validator('name', 'family', 'variant')
    @classmethod
    def validate_required_strings(cls, v, info):
        if not v or len(v.strip()) < 2:
            raise ValueError(f'{info.field_name} must be at least 2 characters')
        return v.strip()
    
    @field_validator('price')
    @classmethod
    def validate_price_positive(cls, v):
        if v <= 0:
            raise ValueError('price must be greater than 0')
        return round(v, 2)
    
    @field_validator('images')
    @classmethod
    def validate_images(cls, v):
        if len(v) > 10:
            raise ValueError('Maximum 10 images allowed')
        return v[:10]


class PricingSlab(BaseModel):
    """SSOT: All fields use camelCase"""
    minQuantity: int
    maxQuantity: Optional[int] = None
    pricePerUnit: float
    timeBasis: Literal["day", "week", "month"] = "day"
    
    @field_validator('minQuantity')
    @classmethod
    def validate_min_quantity(cls, v):
        if v < 1:
            raise ValueError('minQuantity must be at least 1')
        return v
    
    @field_validator('pricePerUnit')
    @classmethod
    def validate_price(cls, v):
        if v < 0:
            raise ValueError('pricePerUnit cannot be negative')
        return round(v, 2)
    
    @model_validator(mode='after')
    def validate_quantity_range(self):
        if self.maxQuantity is not None and self.maxQuantity < self.minQuantity:
            raise ValueError('maxQuantity must be >= minQuantity')
        return self

class ListingCreate(BaseModel):
    """
    Model for sellers to create listings for existing products.
    
    ARCHITECTURAL RULE:
    - Sellers create LISTINGS, NOT products
    - productId references admin-created product template
    - Seller provides: images, description, price (pricingTiers)
    - Price belongs to SELLER (in listing), NOT to PRODUCT
    
    SSOT: All fields use camelCase.
    """
    productId: str = Field(..., description="Product ID (references admin-created product)")
    sellerRole: Literal["Manufacturer", "Dealer", "Distributor", "Trader"]
    specifications: Dict[str, str] = {}  # Vendor's spec values - must match product's specSchema keys
    attributes: Dict[str, Any] = {}  # Variant attributes validated against product's spec templates
    description: Optional[str] = Field(None, max_length=2000, description="Seller's product description")
    images: List[str] = Field(..., min_length=1, description="Mandatory: At least 1 image required from seller")
    quantity: int = Field(..., ge=1, description="Available stock quantity")
    moq: int = Field(..., ge=1, description="Minimum Order Quantity")
    maxCapacity: int = Field(..., ge=1, description="Maximum production/delivery capacity")
    capacityTimeBasis: Literal["day", "week", "month"] = "day"
    pricingSlabs: List[PricingSlab] = Field(..., min_length=1, description="Mandatory: At least 1 pricing tier required")
    leadTime: Optional[str] = None  # e.g., "2-3 days"
    packagingSize: Optional[str] = None  # e.g., "10 pieces/box"
    deliveryLocations: List[str] = []  # Cities/states vendor delivers to
    sellerNotes: Optional[str] = None  # Non-technical notes
    isDraft: bool = True
    purchase_price: Optional[float] = Field(None, ge=0, description="Seller's buying cost per unit")
    selling_price: Optional[float] = Field(None, ge=0, description="Seller's selling price per unit")
    
    @field_validator('productId')
    @classmethod
    def validate_product_id(cls, v):
        try:
            ObjectId(v)
        except:
            raise ValueError('Invalid productId format')
        return v
    
    @field_validator('quantity', 'moq', 'maxCapacity')
    @classmethod
    def validate_positive_int(cls, v, info):
        if v < 1:
            raise ValueError(f'{info.field_name} must be at least 1')
        return v
    
    @field_validator('images')
    @classmethod
    def validate_images(cls, v):
        if len(v) > 10:
            raise ValueError('Maximum 10 images allowed')
        # Validate Cloudinary URL format
        CLOUDINARY_CLOUD_NAME = 'dco24qmoq'
        valid_prefix = f'https://res.cloudinary.com/{CLOUDINARY_CLOUD_NAME}/'
        for i, url in enumerate(v):
            if not url.startswith(valid_prefix):
                raise ValueError(f'Image {i+1}: Invalid image URL. Must be from Cloudinary')
        return v
    
    @model_validator(mode='after')
    def validate_moq_capacity(self):
        if self.moq > self.maxCapacity:
            raise ValueError('MOQ cannot exceed maxCapacity')
        return self

class ListingUpdate(BaseModel):
    """SSOT: All fields use camelCase"""
    specifications: Optional[Dict[str, str]] = None
    description: Optional[str] = None
    images: Optional[List[str]] = None
    quantity: Optional[int] = None
    moq: Optional[int] = None
    maxCapacity: Optional[int] = None
    capacityTimeBasis: Optional[Literal["day", "week", "month"]] = None
    pricingSlabs: Optional[List[PricingSlab]] = None
    sellerRole: Optional[Literal["Manufacturer", "Dealer", "Distributor", "Trader"]] = None
    leadTime: Optional[str] = None
    packagingSize: Optional[str] = None
    deliveryLocations: Optional[List[str]] = None
    sellerNotes: Optional[str] = None
    stockStatus: Optional[Literal["in_stock", "limited", "made_to_order", "out_of_stock"]] = None
    
    @field_validator('images')
    @classmethod
    def validate_images(cls, v):
        if v is None:
            return v
        if len(v) > 10:
            raise ValueError('Maximum 10 images allowed')
        # Validate Cloudinary URL format
        CLOUDINARY_CLOUD_NAME = 'dco24qmoq'
        valid_prefix = f'https://res.cloudinary.com/{CLOUDINARY_CLOUD_NAME}/'
        for i, url in enumerate(v):
            if not url.startswith(valid_prefix):
                raise ValueError(f'Image {i+1}: Invalid image URL. Must be from Cloudinary')
        return v

class EnquiryCreate(BaseModel):
    """SSOT: All fields use camelCase"""
    listingId: str
    quantity: int
    message: Optional[str] = None
    
    @field_validator('listingId')
    @classmethod
    def validate_listing_id(cls, v):
        try:
            ObjectId(v)
        except:
            raise ValueError('Invalid listingId format')
        return v
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v < 1:
            raise ValueError('quantity must be at least 1')
        return v

class SearchQuery(BaseModel):
    query: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    city: Optional[str] = None
    state: Optional[str] = None
    expand_to_all_india: bool = False
    category_id: Optional[str] = None
    min_quantity: Optional[int] = None
    max_price: Optional[float] = None
    skip: int = 0
    limit: int = DEFAULT_PAGE_SIZE
    
    @field_validator('query')
    @classmethod
    def validate_query(cls, v):
        return sanitize_search_query(v, max_length=200)
    
    @field_validator('skip')
    @classmethod
    def validate_skip(cls, v):
        return max(0, v)
    
    @field_validator('limit')
    @classmethod
    def validate_limit(cls, v):
        return min(max(1, v), MAX_PAGE_SIZE)
    
    @field_validator('latitude')
    @classmethod
    def validate_latitude(cls, v):
        if v is not None and (v < -90 or v > 90):
            raise ValueError('latitude must be between -90 and 90')
        return v
    
    @field_validator('longitude')
    @classmethod
    def validate_longitude(cls, v):
        if v is not None and (v < -180 or v > 180):
            raise ValueError('longitude must be between -180 and 180')
        return v

# ============== AUTH DEPENDENCY ==============

async def verify_firebase_token(token: str) -> dict:
    """Verify a Firebase ID token and return its decoded claims (fail-closed).

    - Firebase Admin not initialised -> 503 AUTH_UNAVAILABLE. No token is ever
      accepted as an identity; there is no development shortcut.
    - Invalid, malformed, expired, revoked or disabled credentials -> 401.
    - Certificate/network verification failure -> 503 AUTH_UNAVAILABLE.
    Revocation is checked on every call (check_revoked=True).
    """
    if not firebase_initialized:
        logger.error("Auth unavailable: Firebase Admin is not initialised")
        raise HTTPException(status_code=503, detail="AUTH_UNAVAILABLE")
    try:
        return firebase_auth.verify_id_token(token, check_revoked=True)
    except firebase_auth.RevokedIdTokenError:
        logger.warning("Firebase token rejected: revoked")
        raise HTTPException(status_code=401, detail="Token revoked")
    except (
        firebase_auth.ExpiredIdTokenError,
        firebase_auth.InvalidIdTokenError,
        firebase_auth.UserDisabledError,
        ValueError,
    ) as e:
        logger.warning(f"Firebase token rejected: {type(e).__name__}")
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    except Exception as e:
        logger.error(f"Firebase verification unavailable: {type(e).__name__}")
        raise HTTPException(status_code=503, detail="AUTH_UNAVAILABLE")

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Verify Firebase token and get user from MongoDB.
    
    NEW ARCHITECTURE:
    - If user doesn't exist in MongoDB, create with pending status
    - Sync email verification status from Firebase to MongoDB
    - Return user regardless of email verification status
    """
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authorization token missing")

    try:
        token = credentials.credentials
        
        # Verify Firebase ID token
        decoded_token = await verify_firebase_token(token)
        firebaseUid = decoded_token['uid']
        email = decoded_token.get('email', '')
        # NOTE: We DO NOT use Firebase email_verified for business logic
        # MongoDB isEmailVerified is the SINGLE SOURCE OF TRUTH
        
        # Log firebaseUid for debugging (masked for privacy)
        masked_uid = f"{firebaseUid[:8]}...{firebaseUid[-4:]}" if len(firebaseUid) > 12 else firebaseUid
        logger.info(f"🔐 Auth: firebaseUid={masked_uid}")
        
        # Get user from MongoDB - SSOT: Use camelCase field name
        user = await db.users.find_one({"firebaseUid": firebaseUid})
        
        # NEW ARCHITECTURE: Create user immediately if not exists
        if not user:
            logger.info(f"🔐 Auth: Creating new user for firebaseUid={masked_uid}")
            now = datetime.now(timezone.utc)
            verification_deadline = now + timedelta(hours=24)
            
            # OTP-BASED VERIFICATION: Check if email was verified via OTP
            # If OTP was verified recently, mark user as email verified immediately
            is_email_verified = False
            try:
                from services.otp_service import get_registration_otp_service
                otp_service = get_registration_otp_service(db)
                is_email_verified = await otp_service.is_email_verified_via_otp(email)
                if is_email_verified:
                    logger.info(f"🔐 Auth: Email {email} verified via OTP, setting isEmailVerified=True")
            except Exception as otp_err:
                logger.warning(f"OTP verification check failed: {otp_err}")
            
            user = {
                "_id": ObjectId(),
                "firebaseUid": firebaseUid,
                "email": email,
                "roles": ["buyer"],  # Default role
                "isAdmin": False,
                "profile": None,  # Profile completion required
                "profileComplete": False,
                "gst": {
                    "number": None,
                    "status": None,
                    "verified": False
                },
                "isEmailVerified": is_email_verified,  # SSOT: True if OTP verified, else False
                "status": "active" if is_email_verified else "pending",
                "verificationDeadline": verification_deadline,
                "accountStatus": "active",
                "canLogin": True,
                "isActive": True,
                "deletedAt": None,
                "deletionReason": None,
                "subscription": {
                    "plan": "free",
                    "status": "free",
                    "startDate": now,
                    "endDate": None,
                    "trialEndsAt": None,
                    "inquiryLimit": 5,
                    "enquiriesThisMonth": 0,
                    "enquiriesResetAt": now + timedelta(days=30)
                },
                "favourites": [],
                "recentSearches": [],
                "createdAt": now,
                "updatedAt": now
            }
            await db.users.insert_one(user)
            logger.info(f"🔐 Auth: Created user: {email}, isEmailVerified={is_email_verified}")
        else:
            logger.info(f"🔐 Auth: User found in DB for firebaseUid={masked_uid}")
        
        return serialize_doc(user)
    except HTTPException:
        raise
    except PyMongoError as e:
        logger.error(f"Auth database error: {type(e).__name__}")
        raise HTTPException(status_code=503, detail="DATABASE_UNAVAILABLE")
    except Exception as e:
        logger.error(f"Auth internal error: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Authentication internal error")

async def require_auth(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Require authenticated user"""
    if credentials is None:
        metrics.record_auth_failure("no_credentials")
        raise HTTPException(status_code=401, detail="Authentication required")
    
    user = await get_current_user(credentials)
    if not user:
        metrics.record_auth_failure("user_not_found")
        raise HTTPException(status_code=401, detail="User not found. Please register first.")
    
    # Set user in request context for logging
    user_id = str(user.get("_id", ""))
    set_user_id(user_id)
    
    # Check if account is deleted
    if user.get("accountStatus") == "deleted":
        deleted_at = make_timezone_aware(user.get("deletedAt"))
        if deleted_at:
            # Check if within 30-day grace period
            grace_period_end = deleted_at + timedelta(days=30)
            if datetime.now(timezone.utc) < grace_period_end:
                # Allow login to restore account
                metrics.record_auth_failure("account_deleted_restorable")
                raise HTTPException(
                    status_code=403, 
                    detail="ACCOUNT_DELETED_RESTORABLE",
                    headers={"X-Account-Deleted": "true", "X-Can-Restore": "true"}
                )
            else:
                # Account is archived (past grace period)
                metrics.record_auth_failure("account_permanently_deleted")
                raise HTTPException(status_code=403, detail="Account has been permanently deactivated. Contact support for assistance.")
        metrics.record_auth_failure("account_deactivated")
        raise HTTPException(status_code=403, detail="Account has been deactivated.")
    
    if not user.get("canLogin", True):
        metrics.record_auth_failure("login_restricted")
        raise HTTPException(status_code=403, detail="Account access has been restricted. Contact support.")
    
    # EMPLOYEE ACCESS ENFORCEMENT: Check if employee's boss allows employees
    company_id = user.get("companyId") or user.get("companyOwnerId")
    employee_status = user.get("employeeStatus")
    if company_id and employee_status in ("active", "disabled"):
        try:
            from config.plan_features import get_effective_limits
            # Build a minimal boss user dict for get_effective_limits
            boss_user = {"_id": company_id, "roles": ["seller"], "isSeller": True}
            limits = await get_effective_limits(db, boss_user)
            max_employees = limits.get("maxEmployees", 0)
            if max_employees == 0:
                logger.warning(f"[EMPLOYEE_GUARD] BLOCKED employee {user_id} — boss {company_id} has maxEmployees=0")
                raise HTTPException(
                    status_code=403,
                    detail={
                        "error": "EMPLOYEE_ACCESS_BLOCKED",
                        "message": "Your employer's subscription does not include employee access. Please contact your employer to upgrade their plan.",
                    }
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[EMPLOYEE_GUARD] Error checking employee limits: {e}")
    
    # Record successful auth
    metrics.record_auth_success(user_id)
    
    return user

async def require_verified_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Require email-verified user (for enquiries and publishing).
    
    NEW ARCHITECTURE: Check both isEmailVerified and emailVerified for compatibility
    """
    user = await require_auth(credentials)
    
    # Check both new and legacy verification fields
    is_verified = user.get("isEmailVerified", False) or user.get("emailVerified", False)
    
    if not is_verified:
        metrics.record_auth_failure("email_not_verified")
        raise HTTPException(
            status_code=403, 
            detail="Email verification required. Please verify your email first."
        )
    return user


async def require_profile_complete(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Require user with completed profile for protected actions.
    
    NEW ARCHITECTURE:
    - Must be email verified
    - Must have profile completed
    """
    user = await require_verified_user(credentials)
    
    # Check if profile is complete
    profile = user.get("profile")
    profile_complete = user.get("profileComplete", False)
    
    if not profile or not profile_complete:
        raise HTTPException(
            status_code=403,
            detail="Profile completion required. Please complete your profile first."
        )
    
    return user

async def require_admin(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Require platform admin for admin-only endpoints.

    MongoDB is the single source of truth for platform-admin authorization:
    only a user document with the server-controlled ``isAdmin: true`` flag
    receives admin access. Firebase is still used to authenticate the user's
    identity, but no Firebase custom admin claim is required.

    The flag is protected from ordinary profile updates and must only be
    changed through trusted administrative provisioning/management paths.

    The account must also be usable: suspended, disabled, banned, deactivated or
    archived admins are denied.
    """
    user = await require_auth(credentials)

    mongodb_is_admin = user.get("isAdmin") is True

    structured_logger.info(
        "admin_auth_check",
        user_email=user.get('email'),
        mongodb_flag=mongodb_is_admin,
    )

    if not mongodb_is_admin:
        metrics.record_auth_failure("admin_access_denied")
        raise HTTPException(status_code=403, detail="Admin access required")

    # The admin account itself must still be usable. ``require_auth`` already
    # rejects deleted accounts and ``canLogin == False``; these states are not
    # covered there, and an admin whose account was suspended must lose access.
    account_status = str(user.get("accountStatus") or "active").strip().lower()
    if account_status in ADMIN_BLOCKED_ACCOUNT_STATUSES:
        metrics.record_auth_failure("admin_account_not_active")
        raise HTTPException(status_code=403, detail="Admin access required")

    # Only an explicit False blocks, matching the canonical ``isActive != False``
    # convention used by the publication gates.
    if user.get("isActive") is False:
        metrics.record_auth_failure("admin_account_inactive")
        raise HTTPException(status_code=403, detail="Admin access required")

    return user

async def require_verified_seller(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Require a verified seller for seller product management.
    
    PHASE 3 - SELLER STATE DERIVED (NO sellerStatus FIELD):
    - is_seller = "seller" in user["roles"]
    - is_verified = user["gst"]["verified"] == True
    - is_pending = user["gst"]["status"] == "pending"
    
    User must:
    1. Be authenticated
    2. Have "seller" in roles array
    3. Have active account
    """
    user = await require_auth(credentials)
    
    # PHASE 3: Derive seller status from roles array
    roles = user.get("roles", [])
    is_seller = "seller" in roles

    # P1D: employee identity is not employee authorization. An employee-shaped
    # account must additionally be active, hold a listing-management permission,
    # and have an employer that resolves to a valid seller account.
    #
    # These checks run before the seller-role check because a real employee
    # account carries only the ``employee`` role: testing ``seller`` first
    # refused every employee before its own authorization ran, so
    # /api/seller/listings rejected the same active, permitted employee scope
    # that /api/listings (require_seller_scope) accepts. Buyer-only accounts are
    # neither sellers nor employees and still fail closed below.
    from services.account.identity import (
        EMPLOYEE_ACCESS_ACTIVE,
        employee_access_state,
        has_employee_context,
        load_account,
    )
    account = load_account(user)
    is_employee_account = has_employee_context(account) and (
        account.has_role("employee") or account.declared_account_type == "employee"
    )

    if is_employee_account:
        state = employee_access_state(account)
        if state != EMPLOYEE_ACCESS_ACTIVE:
            from services.account.verdict import default_message as _msg
            reason = "EMPLOYEE_DISABLED" if state == "disabled" else "EMPLOYEE_STATUS_UNKNOWN"
            raise HTTPException(status_code=403, detail={"error": reason, "message": _msg(reason)})
        from utils.permissions import employee_permission_granted, resolve_employer_seller_id
        if not (
            employee_permission_granted(user, "manage_listings")
            or employee_permission_granted(user, "manage_inventory")
        ):
            raise HTTPException(
                status_code=403,
                detail={"error": "PERMISSION_DENIED", "message": "Your employee role does not permit seller listing management."},
            )
        if not await resolve_employer_seller_id(db, account):
            raise HTTPException(
                status_code=403,
                detail={"error": "EMPLOYER_INELIGIBLE", "message": "Your employer's seller account is not eligible for this action."},
            )
    elif not is_seller:
        metrics.record_auth_failure("seller_access_denied")
        raise HTTPException(
            status_code=403, 
            detail="You must register as a seller to access this section."
        )
    
    # Check account is active
    if user.get("accountStatus") == "deleted":
        raise HTTPException(status_code=403, detail="Account is deactivated")

    return user


def require_seller_scope(permission: str):
    """FastAPI dependency factory for a seller-side operation.

    Returns a `SellerScope` (utils.permissions) whose `seller_id` is the employer
    id for an active, permitted employee and the account's own id for a seller or
    admin. Admission and the employee lifecycle are enforced by the single
    business-tool verdict, so this cannot drift from the rest of the P1 work:
    buyer-only -> 403 ROLE_REQUIRED; disabled -> 403 EMPLOYEE_DISABLED;
    pending/missing/unknown -> 403 EMPLOYEE_STATUS_UNKNOWN; an active employee
    without `permission` -> 403 PERMISSION_DENIED; an ineligible employer ->
    403 EMPLOYER_INELIGIBLE. Every refusal happens inside the dependency, before
    the route body, so a denied request performs no database write.
    """
    async def _dependency(user: dict = Depends(require_auth)):
        from utils.permissions import resolve_seller_write_scope
        return await resolve_seller_write_scope(db, user, permission)
    return _dependency


async def require_seller_account(credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    """Admission for seller-side READS, without deciding the operation.

    `require_verified_seller` admits an employee only when it holds
    `manage_listings` or `manage_inventory` - both of which are the SAME
    `inventory.edit` bit. That is right for writes, but it made every read in the
    seller router unreachable for an employee granted only `inventory.view`,
    `reports.view` or `quotations.view`, and it forced the read routes to borrow
    an inventory *write* permission just to be admitted.

    This dependency keeps EVERY gate `require_verified_seller` applies - role,
    employer resolution, employee lifecycle, deleted account - and drops only the
    `manage_listings`/`manage_inventory` clause, so each read route can then ask
    `_resolve_actor_scope` for the exact permission it performs (view_listings,
    view_reports, view_dashboard, view_enquiries). It deliberately grants
    nothing: a caller admitted here still has to pass that operation check.

    Authentication mirrors `require_verified_seller` exactly (`security` ->
    `require_auth(credentials)`) rather than adding a `Depends(require_auth)`
    edge, so both guards share one auth path.

    Writers continue to use `require_verified_seller`, so the write admission bar
    is unchanged.
    """
    user = await require_auth(credentials)

    roles = user.get("roles", [])
    is_seller = "seller" in roles

    from services.account.identity import (
        EMPLOYEE_ACCESS_ACTIVE,
        employee_access_state,
        has_employee_context,
        load_account,
    )
    account = load_account(user)
    is_employee_account = has_employee_context(account) and (
        account.has_role("employee") or account.declared_account_type == "employee"
    )

    if is_employee_account:
        state = employee_access_state(account)
        if state != EMPLOYEE_ACCESS_ACTIVE:
            from services.account.verdict import default_message as _msg
            reason = "EMPLOYEE_DISABLED" if state == "disabled" else "EMPLOYEE_STATUS_UNKNOWN"
            raise HTTPException(status_code=403, detail={"error": reason, "message": _msg(reason)})
        from utils.permissions import resolve_employer_seller_id
        if not await resolve_employer_seller_id(db, account):
            raise HTTPException(
                status_code=403,
                detail={"error": "EMPLOYER_INELIGIBLE", "message": "Your employer's seller account is not eligible for this action."},
            )
    elif not is_seller:
        metrics.record_auth_failure("seller_access_denied")
        raise HTTPException(
            status_code=403,
            detail="You must register as a seller to access this section."
        )

    if user.get("accountStatus") == "deleted":
        raise HTTPException(status_code=403, detail="Account is deactivated")

    return user


async def require_gst_verified_seller(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Require a GST-verified seller for publishing products.
    
    UNIFIED GST SCHEMA - SINGLE SOURCE OF TRUTH:
    gst: {
        number: string,
        status: "pending" | "verified" | "rejected",
        verified: boolean
    }
    
    PERMISSION CONTROL:
    - CASE 1: Not seller -> 403
    - CASE 2: Seller but GST pending -> 403 (for publish)
    - CASE 3: Seller but GST rejected -> 403 (for publish)
    - CASE 4: Seller GST verified -> Allow
    """
    user = await require_verified_seller(credentials)
    
    # Central publication policy (services/publication_eligibility.py): the only
    # authority for GST (gst.verified is True) and seller status. Fail closed.
    from services.publication_eligibility import seller_gst_is_verified, seller_is_publishable
    if not seller_is_publishable(user):
        gst_verified = seller_gst_is_verified(user)
        if not gst_verified:
            raise HTTPException(
                status_code=403,
                detail=f"GST verification required. Current status: {(user.get('gst') or {}).get('status', 'none')}"
            )
        raise HTTPException(
            status_code=403,
            detail="Seller account is not active. Contact support for assistance."
        )
    
    return user

# ============== USER ENDPOINTS ==============

@api_router.post("/users/register")
@limiter.limit("5/minute")
async def register_user(request: Request, user_data: UserCreate):
    """Register a new user after Firebase authentication.
    
    Production-safe: handles duplicate registration gracefully without crash.
    """
    # Check if user already exists by firebaseUid or email
    existing = await db.users.find_one({"$or": [
        {"email": user_data.email},
        {"firebaseUid": user_data.firebaseUid}
    ]})
    
    # If user exists, return their profile (idempotent - no error)
    if existing:
        logger.info(f"User already exists, returning existing profile: {user_data.email}")
        return {"message": "User already registered", "user": serialize_doc(existing)}
    
    # Calculate trial end date (first 50 users get 90 days, rest get 21 days)
    user_count = await db.users.count_documents({})
    trial_days = 90 if user_count < 50 else 21
    
    user_doc = {
        "_id": ObjectId(),
        "email": user_data.email,
        "firebaseUid": user_data.firebaseUid,
        "roles": ["user"],
        "profile": {
            "businessName": user_data.businessName,
            "phone": user_data.phone,
            "city": user_data.city,
            "state": user_data.state,
            "pincode": user_data.pincode,
            "address": user_data.address,
            "latitude": user_data.latitude,
            "longitude": user_data.longitude
        },
        "gst": {
            "number": user_data.gstNumber,
            "status": None,
            "verified": False
        },
        "emailVerified": False,
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),

        # Account status fields for soft delete
        "accountStatus": "active",  # active, deleted, archived
        "isActive": True,
        "canLogin": True,
        "deletedAt": None,
        "deletionReason": None,

                                                                         
        "subscription": {
            "plan": "trial",
            "status": "trial",
            "startDate": datetime.now(timezone.utc),
            "trialEndsAt": datetime.now(timezone.utc) + timedelta(days=trial_days),
            "endDate": None,
            "inquiryLimit": 10,
            "enquiriesThisMonth": 0,
            "enquiriesResetAt": datetime.now(timezone.utc) + timedelta(days=30)
        },

        "favourites": [],
        "recentSearches": [],
        "isAdmin": False
    }
    
    # --- Approved user-schema extensions (single source: schema_state_service) ---
    # No-op while the baseline schema is active: only fields an administrator
    # approved AND activated are filled or accepted here. Unapproved proposals
    # and protected business fields never reach the document.
    try:
        from services.user_schema_contract import apply_approved_schema_to_registration

        try:
            _raw_payload = await request.json()
        except Exception:
            _raw_payload = {}
        await apply_approved_schema_to_registration(
            db, user_doc, _raw_payload if isinstance(_raw_payload, dict) else {}
        )
    except Exception as schema_error:  # noqa: BLE001 - registration must not fail on schema state
        logger.warning(f"Approved user-schema extension skipped for {user_data.email}: {schema_error}")

    try:
        await db.users.insert_one(user_doc)
        logger.info(f"New user registered: {user_data.email}")
        return {"message": "User registered successfully", "user": serialize_doc(user_doc)}
    except Exception as e:
        # Handle race condition: if duplicate key error, return existing user
        if "duplicate key" in str(e).lower() or "E11000" in str(e):
            logger.warning(f"Duplicate key during registration, fetching existing user: {user_data.email}")
            existing = await db.users.find_one({"$or": [
                {"email": user_data.email},
                {"firebaseUid": user_data.firebaseUid}
            ]})
            if existing:
                return {"message": "User already registered", "user": serialize_doc(existing)}
        # Re-raise other errors
        logger.error(f"Registration error: {e}")
        raise HTTPException(status_code=500, detail="Registration failed. Please try again.")

# ============== EMAIL VERIFICATION (Custom Zoho SMTP) ==============

# REMOVED: SendVerificationRequest - no longer needed, we use auth token

@api_router.post("/send-verification")
@limiter.limit("3/minute")
async def send_verification_email(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """
    Send verification email via Resend.
    
    Uses auth token to get user email.
    No request body required - backend knows user from token.
    This is called immediately after Firebase signup.
    
    MIGRATION: Now uses Resend instead of Zoho SMTP.
    """
    from services.email_service import get_email_verification_service
    
    # Get current user from auth token (auto-creates if not exists)
    current_user = await get_current_user(credentials)
    
    # Check if already verified
    if current_user.get("isEmailVerified"):
        return {"success": True, "message": "Email is already verified. Please login."}
    
    email = current_user.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="No email associated with this account")
    
    email_service = get_email_verification_service(db)
    result = await email_service.send_verification_email(email)
    
    if not result["success"]:
        raise HTTPException(status_code=500, detail=result.get("error", "Failed to send email"))
    
    return result

@api_router.get("/verify-email")
async def verify_email_token(token: str):
    """
    Verify email using token from verification link.
    
    Called when user clicks the verification link in their email.
    Returns redirect URL for frontend.
    
    MIGRATION: Now uses Resend-based token verification.
    """
    from services.email_service import get_email_verification_service
    
    if not token:
        raise HTTPException(status_code=400, detail="Invalid verification token")
    
    email_service = get_email_verification_service(db)
    result = await email_service.verify_token(token)
    
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result.get("error", "Verification failed"))
    
    return result

@api_router.post("/resend-verification")
@limiter.limit("3/minute")
async def resend_verification_email(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """
    Resend verification email via Resend.
    
    Uses auth token to get user email.
    No request body required - backend knows user from token.
    Rate limited to prevent abuse.
    
    MIGRATION: Now uses Resend instead of Zoho SMTP.
    """
    from services.email_service import get_email_verification_service
    
    # Get current user from auth token
    current_user = await get_current_user(credentials)
    
    # Check if already verified - no need to resend
    if current_user.get("isEmailVerified"):
        return {"success": True, "message": "Email is already verified. Please login."}
    
    email = current_user.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="No email associated with this account")
    
    email_service = get_email_verification_service(db)
    result = await email_service.send_verification_email(email)
    
    if not result["success"]:
        raise HTTPException(status_code=500, detail=result.get("error", "Failed to send email"))
    
    return result


# ============== OTP-BASED REGISTRATION VERIFICATION ==============
# 
# This replaces the email verification link system.
# OTP acts as a verification layer BEFORE the existing registration flow.
# 
# Flow:
# 1. User enters name + email + password on frontend
# 2. Frontend calls /api/auth/register/request-otp
# 3. User receives 6-digit OTP via email
# 4. User enters OTP on frontend
# 5. Frontend calls /api/auth/register/verify-otp
# 6. On success, frontend proceeds with Firebase signup + existing flow
#

class OTPRequestModel(BaseModel):
    """Request model for OTP request"""
    email: EmailStr
    name: Optional[str] = None
    
    @field_validator('email')
    @classmethod
    def normalize_email(cls, v):
        return v.lower().strip()

class OTPVerifyModel(BaseModel):
    """Request model for OTP verification"""
    email: EmailStr
    otp: str = Field(..., min_length=6, max_length=6)
    
    @field_validator('email')
    @classmethod
    def normalize_email(cls, v):
        return v.lower().strip()
    
    @field_validator('otp')
    @classmethod
    def validate_otp_format(cls, v):
        if not v.isdigit():
            raise ValueError('OTP must contain only digits')
        return v


@api_router.post("/auth/register/request-otp")
@limiter.limit("5/minute")
async def request_registration_otp(
    request: Request,
    data: OTPRequestModel
):
    """
    Request OTP for registration verification.
    
    This is the first step in the OTP-based registration flow.
    OTP is sent to the user's email address.
    
    Security:
    - Rate limited: 5 requests per minute
    - Max 5 OTP requests per email per hour
    - 30-second cooldown between requests
    
    Returns:
        - success: bool
        - message: str
        - expires_at: ISO timestamp (when OTP expires)
        - cooldown_until: ISO timestamp (when can request again)
    """
    from services.otp_service import get_registration_otp_service
    
    otp_service = get_registration_otp_service(db)
    result = await otp_service.request_otp(data.email, data.name)
    
    if not result["success"]:
        error_code = result.get("error_code", "unknown")
        
        if error_code == "rate_limit_exceeded":
            raise HTTPException(status_code=429, detail=result["message"])
        elif error_code == "cooldown":
            raise HTTPException(
                status_code=429, 
                detail={
                    "message": result["message"],
                    "cooldown_remaining": result.get("cooldown_remaining")
                }
            )
        elif error_code == "email_already_registered":
            raise HTTPException(status_code=409, detail=result["message"])
        else:
            raise HTTPException(status_code=400, detail=result["message"])
    
    return result


@api_router.post("/auth/register/verify-otp")
@limiter.limit("10/minute")
async def verify_registration_otp(
    request: Request,
    data: OTPVerifyModel
):
    """
    Verify OTP for registration.
    
    This is the second step in the OTP-based registration flow.
    After successful verification, the frontend proceeds with Firebase signup.
    
    Security:
    - Rate limited: 10 requests per minute
    - Max 5 verification attempts per OTP
    - OTP expires after 10 minutes
    
    Returns:
        - success: bool
        - message: str
        - verified: bool (true if OTP is valid)
        - email: str (confirmed email if verified)
        - attempts_remaining: int (if verification failed)
    """
    from services.otp_service import get_registration_otp_service
    
    otp_service = get_registration_otp_service(db)
    result = await otp_service.verify_otp(data.email, data.otp)
    
    if not result["success"]:
        error_code = result.get("error_code", "unknown")
        
        if error_code == "max_attempts_exceeded":
            raise HTTPException(status_code=429, detail=result["message"])
        elif error_code == "otp_expired":
            raise HTTPException(status_code=410, detail=result["message"])
        elif error_code == "invalid_otp":
            # Return 400 but include attempts remaining
            raise HTTPException(
                status_code=400, 
                detail={
                    "message": result["message"],
                    "attempts_remaining": result.get("attempts_remaining")
                }
            )
        else:
            raise HTTPException(status_code=400, detail=result["message"])
    
    return result


@api_router.get("/auth/register/otp-status")
async def check_otp_status(email: str):
    """
    Check OTP verification status for an email.
    
    Used by frontend to check if user has already verified OTP.
    This is helpful when user refreshes the page during registration.
    
    Returns:
        - verified: bool
        - message: str
    """
    from services.otp_service import get_registration_otp_service
    
    email = email.lower().strip()
    otp_service = get_registration_otp_service(db)
    is_verified = await otp_service.is_email_verified_via_otp(email)
    
    return {
        "verified": is_verified,
        "message": "Email verified via OTP" if is_verified else "Email not verified"
    }


@api_router.post("/auth/complete-profile")
@limiter.limit("5/minute")
async def complete_profile(
    request: Request,
    profile_data: ProfileCompleteCreate,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """
    NEW ARCHITECTURE - COMPLETE PROFILE (UPDATE EXISTING USER)
    
    Flow:
    1. User already exists in MongoDB (created on signup via get_current_user)
    2. User verifies email (Firebase)
    3. On login, isEmailVerified syncs to true
    4. User fills profile form
    5. This endpoint UPDATES the existing user with profile data
    
    PHASE 2 - DATABASE UPDATE STRUCTURE (STRICTLY ALIGNED):
    - roles: ["buyer"] or ["buyer", "seller"]
    - gst.number: seller only
    - gst.status: "pending" for seller, null for buyer
    
    PHASE 6 - PINCODE GEO LOGIC:
    - Validate pincode exists in pincodes collection
    - Fetch latitude & longitude
    - Save to profile.latitude, profile.longitude
    """
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authorization token required")
    
    try:
        # Verify Firebase token
        token = credentials.credentials
        decoded_token = await verify_firebase_token(token)
        firebase_uid = decoded_token['uid']
        email = decoded_token.get('email', '')
        
        # Get existing user (should exist from get_current_user auto-creation)
        existing = await db.users.find_one({"firebaseUid": firebase_uid})
        
        if not existing:
            # Edge case: user doesn't exist yet - create them
            logger.warning(f"User not found during profile completion, creating: {email}")
        
        # ENTERPRISE FIX: Use MongoDB isEmailVerified as SINGLE SOURCE OF TRUTH
        # Do NOT use Firebase email_verified here
        mongo_verified = existing.get("isEmailVerified", False) if existing else False
        if not mongo_verified:
            raise HTTPException(
                status_code=403,
                detail="Email verification required. Please check your inbox and verify your email first."
            )
        
        # Check if profile is already complete
        if existing and existing.get("profileComplete"):
            logger.info(f"User profile already completed: {email}")
            return {"message": "Profile already completed", "user": serialize_doc(existing)}
        
        # PHASE 6 - PINCODE GEO LOGIC
        latitude = None
        longitude = None
        pincode_doc = await db.pincodes.find_one({"pincode": profile_data.pincode})
        if pincode_doc:
            latitude = pincode_doc.get("latitude")
            longitude = pincode_doc.get("longitude")
            logger.info(f"Pincode {profile_data.pincode} found: lat={latitude}, lng={longitude}")
        else:
            logger.warning(f"Pincode {profile_data.pincode} not found in pincodes collection")
        
        # Calculate trial end date (90 days as per spec)
        now = datetime.now(timezone.utc)
        trial_days = 90
        
        # Calculate next month for enquiriesResetAt
        next_month = now.replace(day=1) + timedelta(days=32)
        next_month = next_month.replace(day=1)  # First day of next month
        
        # PHASE 2 - BUILD ROLES ARRAY
        if profile_data.role == "seller":
            roles = ["buyer", "seller"]
            gst_number = profile_data.gstNumber
            gst_status = "pending"
            
            # Generate seller slug from business name
            seller_slug = generate_seller_slug(profile_data.businessName)
            
            # Check for slug uniqueness and append suffix if needed
            existing_slugs = await db.users.distinct("sellerSlug")
            if seller_slug in existing_slugs:
                counter = 2
                while f"{seller_slug}-{counter}" in existing_slugs:
                    counter += 1
                seller_slug = f"{seller_slug}-{counter}"
            
            # Platform registration year (auto-generated from account creation)
            platform_registration_year = now.year
            if existing and existing.get("createdAt"):
                created_at = existing.get("createdAt")
                if hasattr(created_at, 'year'):
                    platform_registration_year = created_at.year
            
            # Enterprise establishment year (user input, editable only once)
            enterprise_establishment_year = profile_data.enterpriseEstablishmentYear
            
            # Seller banner image (optional)
            seller_banner = profile_data.sellerBannerImage
        else:
            roles = ["buyer"]
            gst_number = None
            gst_status = None
            seller_slug = None
            platform_registration_year = None
            enterprise_establishment_year = None
            seller_banner = None
        
        # Build update document
        update_doc = {
            "roles": roles,
            "profile": {
                "businessName": profile_data.businessName,
                "phone": profile_data.phone,
                "city": profile_data.city,
                "state": profile_data.state,
                "pincode": profile_data.pincode,
                "address": profile_data.address,
                "latitude": latitude,
                "longitude": longitude
            },
            "profileComplete": True,
            "gst": {
                "number": gst_number,
                "status": gst_status,
                "verified": False
            },
            "isEmailVerified": True,
            "emailVerified": True,
            "status": "active",
            "subscription": {
                "plan": "trial",
                "status": "trial",
                "startDate": now,
                "endDate": None,
                "trialEndsAt": now + timedelta(days=trial_days),
                "inquiryLimit": 10,
                "enquiriesThisMonth": 0,
                "enquiriesResetAt": next_month
            },
            "updatedAt": now
        }
        
        # Add seller-specific fields if seller
        if profile_data.role == "seller":
            update_doc["sellerSlug"] = seller_slug
            update_doc["platformRegistrationYear"] = platform_registration_year
            update_doc["enterpriseEstablishmentYear"] = enterprise_establishment_year
            update_doc["sellerBannerImage"] = seller_banner
            # Track that establishment year has been set (cannot be edited again)
            update_doc["establishmentYearLocked"] = True
        
        if existing:
            # UPDATE existing user
            await db.users.update_one(
                {"_id": existing["_id"]},
                {
                    "$set": update_doc,
                    "$unset": {"verificationDeadline": ""}
                }
            )
            # Get updated user
            updated_user = await db.users.find_one({"_id": existing["_id"]})
            logger.info(f"Profile completed for existing user: {email}, role: {profile_data.role}")
            
            return {
                "message": "Profile completed successfully",
                "user": serialize_doc(updated_user),
                "isSeller": "seller" in roles,
                "gstStatus": gst_status
            }
        else:
            # CREATE new user (edge case)
            user_doc = {
                "_id": ObjectId(),
                "email": email,
                "firebaseUid": firebase_uid,
                "isAdmin": False,
                "accountStatus": "active",
                "canLogin": True,
                "isActive": True,
                "deletedAt": None,
                "deletionReason": None,
                "favourites": [],
                "recentSearches": [],
                "createdAt": now,
                **update_doc
            }
            
            await db.users.insert_one(user_doc)
            logger.info(f"New user registered via profile completion: {email}, role: {profile_data.role}")
            
            return {
                "message": "Profile completed successfully",
                "user": serialize_doc(user_doc),
                "isSeller": "seller" in roles,
                "gstStatus": gst_status
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Profile completion error: {e}")
        raise HTTPException(status_code=500, detail="Profile completion failed. Please try again.")


@api_router.get("/auth/check-registration")
async def check_registration_status(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    ENTERPRISE FIX: Check user registration and profile completion status.
    
    MongoDB isEmailVerified is the SINGLE SOURCE OF TRUTH.
    Firebase email_verified is NOT used for business logic.
    
    Returns:
    - profileComplete: true if user has completed profile
    - isEmailVerified: true if email is verified (from MongoDB)
    - needsVerification: true if email needs verification
    - user: MongoDB user profile if exists
    """
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authorization token required")
    
    try:
        # Get user (auto-created by get_current_user if not exists)
        user = await get_current_user(credentials)
        
        if user:
            profile_complete = user.get("profileComplete", False)
            # SSOT: Use ONLY MongoDB isEmailVerified
            is_email_verified = user.get("isEmailVerified", False)
            
            return {
                "profileComplete": profile_complete,
                "isEmailVerified": is_email_verified,
                "needsVerification": not is_email_verified,
                "needsProfileCompletion": not profile_complete and is_email_verified,
                "user": user
            }
        else:
            # This shouldn't happen as get_current_user auto-creates
            return {
                "profileComplete": False,
                "isEmailVerified": False,
                "needsVerification": True,
                "needsProfileCompletion": False,
                "email": "",
                "firebaseUid": ""
            }
            
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Check registration error: {e}")
        raise HTTPException(status_code=500, detail="Failed to check registration status")


@api_router.post("/auth/cleanup-for-reregister")
@limiter.limit("3/minute")
async def cleanup_for_reregister(request: Request, email: str = Body(..., embed=True)):
    """
    STEP 6 - HANDLE RE-REGISTRATION SAFELY
    
    Before creating a new Firebase user on signup, call this endpoint to:
    - Check if unverified user exists
    - Delete from both MongoDB and Firebase
    - Allow clean re-registration
    
    This prevents:
    - "Email already exists in Firebase but not in database" error
    """
    try:
        # Find existing unverified user by email
        mongo_user = await db.users.find_one({"email": email})
        
        if not mongo_user:
            return {"message": "No existing user found", "cleaned": False}
        
        # Only cleanup if NOT email verified
        is_verified = mongo_user.get("isEmailVerified", False) or mongo_user.get("emailVerified", False)
        
        if is_verified:
            raise HTTPException(
                status_code=400,
                detail="Email already registered and verified. Please login instead."
            )
        
        # User exists but not verified - clean up
        firebase_uid = mongo_user.get("firebaseUid")
        
        # Delete from Firebase first
        if firebase_uid and firebase_initialized:
            try:
                firebase_auth.delete_user(firebase_uid)
                logger.info(f"🧹 Re-registration cleanup: Deleted Firebase user for {email}")
            except Exception as fb_err:
                # Firebase user might not exist or already deleted
                logger.warning(f"⚠️ Could not delete Firebase user for {email}: {fb_err}")
        
        # Delete from MongoDB
        await db.users.delete_one({"_id": mongo_user["_id"]})
        logger.info(f"🧹 Re-registration cleanup: Deleted MongoDB user for {email}")
        
        return {
            "message": "Previous unverified registration cleaned up",
            "cleaned": True,
            "email": email
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cleanup for re-register error: {e}")
        raise HTTPException(status_code=500, detail="Failed to cleanup for re-registration")


# ============================================================================
# OTP-BASED PASSWORD RESET ENDPOINTS
# ============================================================================

class PasswordResetRequest(BaseModel):
    email: str = Field(..., description="User's registered email")

class PasswordResetVerifyOTP(BaseModel):
    email: str = Field(..., description="User's registered email")
    otp: str = Field(..., min_length=6, max_length=6, description="6-digit OTP")

class PasswordResetComplete(BaseModel):
    email: str = Field(..., description="User's registered email")
    reset_token: str = Field(..., description="Reset token from OTP verification")
    new_password: str = Field(..., min_length=6, description="New password")


@api_router.post("/auth/password-reset/request-otp")
@limiter.limit("5/minute")
async def request_password_reset_otp(request: Request, data: PasswordResetRequest):
    """
    Step 1: Request OTP for password reset.
    
    Sends a 6-digit OTP to the user's email if registered.
    OTP is valid for 10 minutes.
    
    Rate limit: 3 OTPs per email per hour.
    """
    from services.email_service import PasswordResetOTPService
    
    otp_service = PasswordResetOTPService(db)
    result = await otp_service.generate_otp(data.email)
    
    if not result.get("success"):
        raise HTTPException(status_code=429, detail=result.get("message"))
    
    return result


@api_router.post("/auth/password-reset/verify-otp")
@limiter.limit("10/minute")
async def verify_password_reset_otp(request: Request, data: PasswordResetVerifyOTP):
    """
    Step 2: Verify OTP and get reset token.
    
    Returns a reset_token if OTP is valid.
    Reset token is valid for 15 minutes.
    
    Max 5 attempts per OTP.
    """
    from services.email_service import PasswordResetOTPService
    
    otp_service = PasswordResetOTPService(db)
    result = await otp_service.verify_otp(data.email, data.otp)
    
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message"))
    
    return result


@api_router.post("/auth/password-reset/complete")
@limiter.limit("5/minute")
async def complete_password_reset(request: Request, data: PasswordResetComplete):
    """
    Step 3: Complete password reset with new password.
    
    Requires valid reset_token from OTP verification.
    Updates password in Firebase.
    """
    import hashlib
    
    email = data.email.lower().strip()
    reset_token_hash = hashlib.sha256(data.reset_token.encode()).hexdigest()
    
    # Find OTP record with valid reset token
    otp_record = await db.password_reset_otps.find_one({
        "email": email,
        "resetTokenHash": reset_token_hash,
        "isUsed": True,
        "resetTokenExpiresAt": {"$gt": datetime.now(timezone.utc)}
    })
    
    if not otp_record:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset token. Please request a new OTP."
        )
    
    # Get user from database
    user = await db.users.find_one({"email": email})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    firebase_uid = user.get("firebaseUid")
    if not firebase_uid:
        raise HTTPException(status_code=400, detail="User account not properly configured")
    
    # Update password in Firebase
    if not firebase_initialized:
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    
    try:
        firebase_auth.update_user(firebase_uid, password=data.new_password)
        logger.info(f"Password reset successful for {email}")
        
        # Invalidate the reset token
        await db.password_reset_otps.update_one(
            {"_id": otp_record["_id"]},
            {"$set": {"resetTokenHash": None, "passwordChangedAt": datetime.now(timezone.utc)}}
        )
        
        # Send confirmation email
        from services.email_service import send_email, _get_email_wrapper
        
        content = """
        <h2 style="color: #0B3C5D; margin-top: 0;">Password Changed Successfully</h2>
        
        <p>Your password has been successfully changed.</p>
        
        <div style="background: #d4edda; padding: 15px; border-radius: 8px; border-left: 4px solid #28a745; margin: 20px 0;">
            <p style="margin: 0; color: #155724;">
                <strong>✓ Your password has been updated.</strong><br>
                You can now login with your new password.
            </p>
        </div>
        
        <p style="color: #666;">If you didn't make this change, please contact our support team immediately.</p>
        
        <p>Best Regards,<br>UdyogConnect Security Team</p>
        """
        
        html = _get_email_wrapper(content, "Password Changed - UdyogConnect")
        await send_email(
            to_email=email,
            subject="Your Password Has Been Changed - UdyogConnect",
            html_content=html
        )
        
        return {
            "success": True,
            "message": "Password changed successfully. You can now login with your new password."
        }
        
    except Exception as e:
        logger.error(f"Failed to reset password for {email}: {e}")
        raise HTTPException(status_code=500, detail="Failed to reset password. Please try again.")


@api_router.get("/users/me")
async def get_current_user_profile(user: dict = Depends(require_auth)):
    """Get current user profile"""
    return serialize_doc(user)

@api_router.get("/subscription/status")
async def get_subscription_status_api(user: dict = Depends(require_auth)):
    """Get current user's subscription status, plan, and feature limits (with overrides)."""
    from config.plan_features import get_effective_limits
    # This endpoint serves every signed-in account, so resolve the authenticated
    # account's own subscription - or, for an authorized employee, the employer's
    # subscription - rather than requiring a seller scope (P1c).
    limits = await get_effective_limits(db, user, account_owner=True)
    plan = limits.pop("plan", "free")
    is_expired = limits.pop("isExpired", False)
    status = limits.pop("status", "free")

    # Get endDate from sub doc. This endpoint serves every signed-in account, so a
    # buyer resolves to its own subscription record; seller/employee/admin keep
    # their existing business scope (resolve_seller_id refuses non-seller accounts).
    from utils.permissions import resolve_account_owner_id
    seller_id = resolve_account_owner_id(user)
    sub = await db.subscriptions.find_one({"userId": ObjectId(seller_id)})
    end_date = sub.get("endDate") if sub else None

    return {
        "plan": plan,
        "status": status,
        "isExpired": is_expired,
        "features": limits,
        "endDate": end_date.isoformat() if end_date else None,
    }


@api_router.put("/users/me")
async def update_user_profile(request: Request, update_data: UserUpdate, user: dict = Depends(require_auth)):
    """Update current user profile.

    GST: a seller may submit a GSTIN here; its verification state is never
    seller-controlled. The GSTIN is applied through the shared
    ``services.gstin_service`` after the ordinary profile fields, so a changed
    GSTIN resets verification exactly as it does on the seller profile endpoint.
    """
    update_dict = {k: v for k, v in update_data.dict().items() if v is not None}
    submitted_gstin = update_dict.pop("gstNumber", None)
    update_dict["updatedAt"] = datetime.now(timezone.utc)

    # Loudly refuse an attempt to write verification state rather than silently
    # dropping it: a seller must never believe its profile call verified GST.
    try:
        _body = await request.json()
    except Exception:  # noqa: BLE001 - a non-JSON body has nothing to inspect
        _body = None
    if isinstance(_body, dict):
        forbidden = sorted(
            key for key in ("gstStatus", "gstDocument", "gstVerified", "gst")
            if key in _body
        )
        if forbidden:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "GSTIN_VERIFICATION_NOT_SELLER_CONTROLLED",
                    "message": (
                        "GST verification is set only by an administrator. "
                        "Submit gstNumber to register or correct a GSTIN."
                    ),
                    "fields": forbidden,
                },
            )

    # Approved user-schema extensions: validated against the same canonical
    # schema registration and migrations use (single entry point below).
    try:
        from services.user_schema_contract import SchemaValidationError, validated_profile_update

        try:
            _raw_payload = await request.json()
        except Exception:
            _raw_payload = {}
        await validated_profile_update(db, update_dict, _raw_payload if isinstance(_raw_payload, dict) else {})
    except SchemaValidationError as schema_error:
        raise HTTPException(
            status_code=422,
            detail={"error": "SCHEMA_VALIDATION_FAILED", "fields": schema_error.errors},
        )
    except Exception as schema_error:  # noqa: BLE001 - profile update must not fail on schema state
        logger.warning(f"Approved user-schema validation skipped for {user.get('_id')}: {schema_error}")

    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": update_dict}
    )

    # GSTIN is not an ordinary profile field: it goes through the one service so
    # the same/​changed/invalid/duplicate rules hold on both profile endpoints.
    if submitted_gstin is not None:
        from services.gstin_service import GstinError, update_seller_gstin

        try:
            await update_seller_gstin(db, ObjectId(user["_id"]), submitted_gstin)
        except GstinError as gstin_error:
            logger.warning(
                f"Profile GSTIN change rejected for {user.get('email')}: {gstin_error}"
            )
            raise HTTPException(
                status_code=gstin_error.status_code,
                detail={"error": gstin_error.code, "message": str(gstin_error)},
            )

    updated_user = await db.users.find_one({"_id": ObjectId(user["_id"])})
    return serialize_doc(updated_user)

@api_router.post("/users/verify-email")
async def verify_email(user: dict = Depends(require_auth)):
    """Mark user email as verified (called after Firebase email verification)"""
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": {"emailVerified": True, "updatedAt": datetime.now(timezone.utc)}}
    )
    return {"message": "Email verified successfully"}

@api_router.post("/users/favourites/{listing_id}")
async def add_favourite(listing_id: str, user: dict = Depends(require_auth)):
    """Add a listing to favourites"""
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$addToSet": {"favourites": listing_id}}
    )
    return {"message": "Added to favourites"}

@api_router.delete("/users/favourites/{listing_id}")
async def remove_favourite(listing_id: str, user: dict = Depends(require_auth)):
    """Remove a listing from favourites"""
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$pull": {"favourites": listing_id}}
    )
    return {"message": "Removed from favourites"}

@api_router.get("/users/favourites")
async def get_favourites(user: dict = Depends(require_auth)):
    """Get user's favourite listings from seller_listings collection"""
    favourite_ids = user.get("favourites", [])
    if not favourite_ids:
        return []
    
    # SSOT: Use seller_listings with status="active" instead of is_draft=False
    listings = await db.sellerListings.find({
        "_id": {"$in": [ObjectId(fid) for fid in favourite_ids]},
        "status": "active"
    }).to_list(100)
    
    return serialize_doc(listings)

@api_router.post("/users/me/gst")
async def upload_gst_certificate(
    owner_name: str = Form(...),
    gst_number: str = Form(...),
    gst_document: UploadFile = File(...),
    user: dict = Depends(require_auth)
):
    """Upload GST certificate with owner details.

    The certificate lands in the admin review queue: verification state is fixed
    at ``pending`` here and can only be changed by an administrator. A submitted
    ``gst_status`` form field is deliberately not accepted — it was previously
    written straight into the document, letting a seller self-verify.
    """
    # Log incoming GST payload for verification
    logger.info(f"GST Upload - User: {user.get('email')}")
    logger.info(f"GST Upload - owner_name: {owner_name}")
    logger.info(f"GST Upload - gst_number: {gst_number}")
    logger.info(f"GST Upload - file: {gst_document.filename}, type: {gst_document.content_type}")
    
    # Validate GST number format
    import re
    gst_pattern = r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$'
    if not re.match(gst_pattern, gst_number.upper()):
        logger.warning(f"GST Upload - Invalid GST format: {gst_number}")
        raise HTTPException(status_code=400, detail="Invalid GST number format")
    
    # Validate file type
    allowed_types = ['application/pdf', 'image/jpeg', 'image/png']
    if gst_document.content_type not in allowed_types:
        logger.warning(f"GST Upload - Invalid file type: {gst_document.content_type}")
        raise HTTPException(
            status_code=400, 
            detail="Invalid file type. Only PDF, JPG, PNG allowed."
        )
    
    # Read file and convert to base64 for storage
    file_content = await gst_document.read()
    
    # Check file size (max 5MB)
    if len(file_content) > 5 * 1024 * 1024:
        logger.warning(f"GST Upload - File too large: {len(file_content)} bytes")
        raise HTTPException(status_code=400, detail="File too large. Max 5MB allowed.")
    
    logger.info(f"GST Upload - File size: {len(file_content)} bytes")
    
    # Encode as base64 for storage in MongoDB
    file_base64 = base64.b64encode(file_content).decode('utf-8')
    document_data = f"data:{gst_document.content_type};base64,{file_base64}"
    
    # Unified GST schema: the certificate is a pending submission. The seller
    # cannot choose the outcome; only an administrator moves it out of pending.
    update_data = {
        "ownerName": owner_name.strip(),
        "gstDocument": document_data,
        "gst_document_filename": gst_document.filename,
        "updatedAt": datetime.now(timezone.utc)
    }

    # A new GSTIN invalidates any previous verification (canonical rule). When the
    # submitted number equals the stored one, verification and its metadata stay
    # exactly as they are.
    from services.gstin_service import GstinError, normalize_gstin, update_seller_gstin

    try:
        await update_seller_gstin(db, ObjectId(user["_id"]), gst_number)
    except GstinError as gstin_error:
        raise HTTPException(
            status_code=gstin_error.status_code,
            detail={"error": gstin_error.code, "message": str(gstin_error)},
        )

    result = await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": update_data}
    )
    
    logger.info(f"GST Upload - MongoDB update result: matched={result.matched_count}, modified={result.modified_count}")
    
    # Verify the update by fetching the user
    updated_user = await db.users.find_one({"_id": ObjectId(user["_id"])})
    if updated_user:
        logger.info("GST Upload - Verified saved data:")
        logger.info(f"  - owner_name: {updated_user.get('owner_name')}")
        logger.info(f"  - gst_number: {updated_user.get('gst_number')}")
        logger.info(f"  - gst_status: {updated_user.get('gst_status')}")
        logger.info(f"  - gst_document present: {bool(updated_user.get('gst_document'))}")
    
    return {
        "message": "GST details uploaded successfully",
        "gstStatus": "pending",
        "gstVerified": False,
        "ownerName": owner_name.strip(),
        "gstNumber": normalize_gstin(gst_number)
    }


# ============== BECOME SELLER ENDPOINT ==============

class BecomeSellerRequest(BaseModel):
    """Request model for becoming a seller - SSOT: camelCase fields
    
    NOTE: No seller_type field - badge comes from each product's sellerRoleForProduct
    """
    businessName: str
    state: str
    city: str
    pincode: str
    gstNumber: str
    
    model_config = {"populate_by_name": True}
    
    @field_validator('businessName')
    @classmethod
    def validate_business_name(cls, v):
        if not v or len(v.strip()) < 2:
            raise ValueError('Business name must be at least 2 characters')
        return v.strip()
    
    @field_validator('state')
    @classmethod
    def validate_state(cls, v):
        if not v or len(v.strip()) < 2:
            raise ValueError('State is required')
        return v.strip()
    
    @field_validator('city')
    @classmethod
    def validate_city(cls, v):
        if not v or len(v.strip()) < 2:
            raise ValueError('City is required')
        return v.strip()
    
    @field_validator('pincode')
    @classmethod
    def validate_pincode(cls, v):
        if not v or len(v.strip()) != 6 or not v.strip().isdigit():
            raise ValueError('Please enter a valid 6-digit PIN code')
        return v.strip()
    
    @field_validator('gstNumber')
    @classmethod
    def validate_gst_number(cls, v):
        if not v:
            raise ValueError('GST number is mandatory for sellers')
        pattern = r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$'
        if not re.match(pattern, v.upper()):
            raise ValueError('Invalid GST number format')
        return v.upper()

@api_router.post("/users/become-seller")
@limiter.limit("3/minute")
async def become_seller(
    request: Request,
    seller_data: BecomeSellerRequest,
    user: dict = Depends(require_auth)
):
    """
    Upgrade user from buyer to seller role.
    
    Requirements:
    - User must not already be a seller
    - GST number is MANDATORY
    - Business details are required
    
    After becoming seller:
    - Products created will be in 'draft' status until GST is verified
    - User can list products immediately (but they stay private)
    - Products become public once GST is verified by admin
    
    NOTE: seller_type is NOT stored on user - badge comes from each product's sellerRoleForProduct
    """
    # P1D: an employee account is managed by its employer and must not
    # self-promote to a standalone seller account. Buyer-only accounts (no
    # employee identity) keep this upgrade path.
    from services.account.identity import has_employee_context, load_account
    _acct = load_account(user)
    if has_employee_context(_acct) and (
        _acct.has_role("employee") or _acct.declared_account_type == "employee"
    ):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "EMPLOYEE_ACCOUNT",
                "message": "Employee accounts are managed by their employer and cannot be upgraded to a seller account.",
            },
        )

    # Check if already a seller. Seller identity is the `seller` ROLE - the only
    # authoritative membership (services/account/account_type.py
    # `is_seller_account`). The legacy `isSeller` compatibility flag is not
    # identity and must not block a legitimate registration on its own.
    if _acct.has_role("seller"):
        raise HTTPException(
            status_code=400,
            detail="You are already registered as a seller"
        )

    # An account carrying the legacy flag AND a verified GST is an inconsistent
    # record: it holds a verification the seller role does not account for, and
    # the $set below would overwrite both `gst.status` and `gst.verified`.
    # Nothing is written; the account has to be reconciled by an admin first.
    # GST verification is never inferred from the flag itself.
    if user.get("isSeller") and (user.get("gst") or {}).get("verified") is True:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "ACCOUNT_STATE_INCONSISTENT",
                "message": (
                    "This account has a verified GST number but no seller role. "
                    "Seller registration would reset that verification, so it "
                    "was not applied. Please contact support to reconcile the account."
                ),
            },
        )
    
    # Check if GST already used by another seller
    existing_gst = await db.users.find_one({
        "gst.number": seller_data.gstNumber,
        "_id": {"$ne": ObjectId(user["_id"])}
    })
    if existing_gst:
        raise HTTPException(
            status_code=409,
            detail="This GST number is already registered with another account"
        )
    
    # Update user to seller (NO seller_type - badge comes from product)
    update_data = {
        "isSeller": True,
        "sellerStatus": "pending",
        "profile.businessName": seller_data.businessName,
        "profile.state": seller_data.state,
        "profile.city": seller_data.city,
        "profile.pincode": seller_data.pincode,
        "gst.number": seller_data.gstNumber,
        "gst.status": "pending",
        "gst.verified": False,
        "updatedAt": datetime.now(timezone.utc)
    }
    
    result = await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {
            "$set": update_data,
            "$addToSet": {"roles": "seller"}
        }
    )
    
    if result.modified_count == 0:
        raise HTTPException(
            status_code=500,
            detail="We couldn't save your business details right now. This is a temporary issue. Please try again in a moment."
        )
    
    # Fetch updated user
    updated_user = await db.users.find_one({"_id": ObjectId(user["_id"])})
    
    logger.info(f"User {user.get('email')} upgraded to seller with GST: {seller_data.gstNumber}")
    
    return {
        "message": "Seller account activated successfully",
        "user": serialize_doc(updated_user),
        "notice": "Your products will be published only after GST verification. You can start creating product listings now."
    }


# ============== ADMIN GST PENDING REVIEWS ENDPOINT ==============

@api_router.get("/admin/gst/pending")
async def admin_get_pending_gst(
    admin: dict = Depends(require_admin),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """
    Get sellers with pending GST verification.
    
    UNIFIED GST SCHEMA - SINGLE SOURCE OF TRUTH:
    gst: {
        number: string,
        status: "pending" | "verified" | "rejected",
        verified: boolean
    }
    
    Query:
    - roles includes "seller"
    - gst.number exists and is not empty
    - gst.status = "pending"
    - gst.verified = false
    """
    # Flexible query: check multiple possible field locations for GST data
    # Some users may have gst.status, others may have gstStatus at root
    query = {
        "$or": [
            {"roles": "seller"},
            {"isSeller": True}
        ],
        "$and": [
            # GST number exists in at least one location
            {"$or": [
                {"gst.number": {"$exists": True, "$nin": [None, ""]}},
                {"gstNumber": {"$exists": True, "$nin": [None, ""]}},
                {"business.gst": {"$exists": True, "$nin": [None, ""]}}
            ]},
            # GST status is pending in at least one location
            {"$or": [
                {"gst.status": "pending"},
                {"gstStatus": "pending"}
            ]},
            # GST is not verified
            {"gst.verified": {"$ne": True}}
        ]
    }
    
    skip = (page - 1) * limit
    total = await db.users.count_documents(query)
    
    users = await db.users.find(query).sort("updatedAt", -1).skip(skip).limit(limit).to_list(length=limit)
    
    results = []
    for user in users:
        gst = user.get("gst", {}) or {}
        profile = user.get("profile", {}) or {}
        business = user.get("business", {}) or {}
        
        # Resolve GST number from multiple locations
        gst_number = gst.get("number") or business.get("gst") or user.get("gstNumber") or ""
        gst_status = gst.get("status") or user.get("gstStatus") or "pending"
        
        results.append({
            "_id": str(user["_id"]),
            "email": user.get("email", ""),
            "business_name": profile.get("businessName") or business.get("name") or user.get("businessName") or "",
            "gst_number": gst_number,
            "gst_status": gst_status,
            "owner_name": profile.get("businessName") or user.get("name") or "",
            "business_location": ", ".join(filter(None, [profile.get("city"), profile.get("state")])),
            "phone": profile.get("phone") or user.get("phone") or "",
            "created_at": user.get("createdAt", ""),
            "updated_at": user.get("updatedAt", "")
        })
    
    # Response format matching frontend: setRequests(data.pending_reviews || [])
    response_data = {
        "pending_reviews": results,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1
    }
    logger.info(f"[GST PENDING] total={total}, page={page}, pages={response_data['pages']}, result_count={len(results)}")
    
    return response_data


# ============== ADMIN GST VERIFICATION ENDPOINT ==============

@api_router.patch("/admin/users/{user_id}/verify-gst")
async def admin_verify_gst(
    user_id: str,
    verified: bool = True,
    admin: dict = Depends(require_admin)
):
    """
    Admin endpoint to verify/reject a seller's GST.
    
    UNIFIED GST SCHEMA - SINGLE SOURCE OF TRUTH:
    gst: {
        number: string,
        status: "pending" | "verified" | "rejected",
        verified: boolean
    }
    
    When GST is verified:
    - gst.status = "verified"
    - gst.verified = true
    - All seller's draft listings become active
    
    When GST is rejected:
    - gst.status = "rejected"
    - gst.verified = false
    - Seller can re-submit GST
    """
    try:
        target_user = await db.users.find_one({"_id": ObjectId(user_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid user ID format")
    
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Check if user is a seller (flexible: check roles OR isSeller flag)
    roles = target_user.get("roles", [])
    is_seller = target_user.get("isSeller", False)
    if "seller" not in roles and not is_seller:
        raise HTTPException(status_code=400, detail="User is not a seller")
    
    # Check GST number exists (flexible: check nested and root locations)
    gst = target_user.get("gst", {}) or {}
    business = target_user.get("business", {}) or {}
    gst_number = gst.get("number") or business.get("gst") or target_user.get("gstNumber")
    if not gst_number:
        raise HTTPException(status_code=400, detail="User has no GST number to verify")
    
    # SSOT: Update only the unified gst schema
    new_status = "verified" if verified else "rejected"
    
    update_data = {
        "gst.number": gst_number,
        "gst.status": new_status,
        "gst.verified": verified,
        "updatedAt": datetime.now(timezone.utc)
    }
    
    # Normalize: ensure "seller" is in roles and isSeller is set
    update_ops: dict = {"$set": update_data}
    if "seller" not in roles:
        update_ops["$addToSet"] = {"roles": "seller"}
    if not is_seller:
        update_data["isSeller"] = True
    
    await db.users.update_one(
        {"_id": ObjectId(user_id)},
        update_ops
    )
    
    listings_published = 0
    
    # If verified, make all seller's draft listings active
    if verified:
        # Authoritative approval transition: a newly onboarded seller in sellerStatus "pending"
        # is promoted to "approved" here, the same conditional write the governance approve route
        # uses. Only a seller still "pending" with GST verified matches, so suspended, banned,
        # rejected or missing-status sellers are never promoted by this route.
        from routers.admin_governance_router import promote_pending_seller
        await promote_pending_seller(db, ObjectId(user_id), datetime.now(timezone.utc))
        # Restore ONLY listings this platform deactivated during a GST revocation (gstRevokedAt).
        from services.seller_listing_gst_lifecycle import restore_seller_listings
        listings_published = await restore_seller_listings(db, ObjectId(user_id))
        if listings_published > 0:
            from services.seo_refresh_queue import enqueue_for_seller
            await enqueue_for_seller(db, ObjectId(user_id), "seller_gst_verified")
        logger.info(f"Admin {admin['email']} verified GST for user {user_id}. Published {listings_published} listings.")
    else:
        # GST rejection revokes marketplace visibility: unpublish every active listing.
        # Stamp the listings this revocation deactivates so re-verification restores exactly those.
        from services.seller_listing_gst_lifecycle import revoke_seller_listings
        listings_unpublished = await revoke_seller_listings(db, ObjectId(user_id))
        if listings_unpublished > 0:
            from services.seo_refresh_queue import enqueue_for_seller
            await enqueue_for_seller(db, ObjectId(user_id), "seller_gst_rejected")
        logger.info(f"Admin {admin['email']} rejected GST for user {user_id}. Unpublished {listings_unpublished} listings.")
    
    return {
        "message": f"GST {'verified' if verified else 'rejected'} successfully",
        "gst": {
            "number": gst_number,
            "status": new_status,
            "verified": verified
        },
        "listingsPublished": listings_published
    }


# ============== CONTACT FORM ENDPOINT ==============

class ContactFormRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: str = Field(..., pattern=r'^[\w\.-]+@[\w\.-]+\.\w+$')
    subject: str = Field(..., pattern=r'^(general|support|seller|buyer|feedback)$')
    message: str = Field(..., min_length=10, max_length=2000)

@api_router.post("/contact")
async def submit_contact_form(request: ContactFormRequest):
    """
    PUBLIC endpoint - no auth required.
    Submit contact form message to admin.
    
    Sends email to admin@udyogconnect.in and confirmation to sender.
    """
    from services.email_service import send_contact_form_email
    
    # Log the contact submission
    logger.info(f"Contact form submission from {request.email}: {request.subject}")
    
    # Store in database for record-keeping
    contact_record = {
        "name": request.name,
        "email": request.email,
        "subject": request.subject,
        "message": request.message,
        "status": "new",
        "createdAt": datetime.now(timezone.utc)
    }
    
    try:
        await db.contact_submissions.insert_one(contact_record)
    except Exception as e:
        logger.warning(f"Failed to save contact submission: {e}")
    
    # Send email
    result = await send_contact_form_email(
        name=request.name,
        email=request.email,
        subject=request.subject,
        message=request.message
    )
    
    if result.get("success"):
        return {
            "success": True,
            "message": "Your message has been sent successfully. We'll get back to you within 24-48 hours."
        }
    else:
        # Even if email fails, we've saved to DB
        logger.error(f"Contact form email failed: {result.get('error')}")
        return {
            "success": True,
            "message": "Your message has been received. We'll get back to you soon.",
            "_email_status": "pending"  # For debugging
        }


# ============== PROFILE UPDATE ENDPOINT ==============

class ProfileUpdateRequest(BaseModel):
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    pincode: Optional[str] = None

@api_router.patch("/users/me/profile")
async def update_profile(
    request: ProfileUpdateRequest,
    user: dict = Depends(require_auth)
):
    """
    Update user profile - limited to contact details only.
    Business name, email, phone, GST are NOT editable here.
    """
    update_data = {"updatedAt": datetime.now(timezone.utc)}
    
    # Only update provided fields
    if request.address is not None:
        update_data["address"] = request.address
    if request.city is not None:
        if not request.city.strip():
            raise HTTPException(status_code=400, detail="City cannot be empty")
        update_data["city"] = request.city.strip()
    if request.state is not None:
        if not request.state.strip():
            raise HTTPException(status_code=400, detail="State cannot be empty")
        update_data["state"] = request.state.strip()
    if request.pincode is not None:
        update_data["pincode"] = request.pincode.strip()
    
    if len(update_data) == 1:  # Only updated_at
        raise HTTPException(status_code=400, detail="No fields to update")
    
    result = await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": update_data}
    )
    
    if result.modified_count == 0:
        raise HTTPException(status_code=400, detail="Profile update failed")
    
    # Return updated user (serialize to handle any ObjectId fields)
    updated_user = await db.users.find_one({"_id": ObjectId(user["_id"])})
    
    return {"message": "Profile updated successfully", "user": serialize_doc(updated_user)}


# ============== EMAIL OTP SYSTEM ==============

import secrets
import hashlib

# OTP Configuration from environment
OTP_LENGTH = int(os.environ.get("OTP_LENGTH", "6"))
OTP_VALIDITY_MINUTES = int(os.environ.get("OTP_VALIDITY_MINUTES", "10"))
OTP_MAX_ATTEMPTS = int(os.environ.get("OTP_MAX_ATTEMPTS", "3"))

def generate_otp() -> str:
    """Generate a random OTP"""
    return ''.join([str(secrets.randbelow(10)) for _ in range(OTP_LENGTH)])

def hash_otp(otp: str) -> str:
    """Hash OTP for secure storage"""
    return hashlib.sha256(otp.encode()).hexdigest()

async def send_email_otp(to_email: str, otp: str, purpose: str) -> bool:
    """
    Send OTP via email using Resend.
    
    MIGRATION: Now uses Resend instead of Zoho SMTP.
    Uses asyncio.to_thread() to run blocking SDK in thread pool.
    
    Returns True if sent successfully, False otherwise.
    In MOCK mode (no credentials), returns True and logs OTP.
    """
    from services.email_service import send_email, _get_email_wrapper, _get_button_html
    
    # Define subject and body based on purpose
    subject_map = {
        "verify_current_email": "Verify Your Current Email - Udyog Connect",
        "verify_new_email": "Verify Your New Email - Udyog Connect",
        "verify_mobile_change": "Verify Mobile Number Change - Udyog Connect"
    }
    
    body_html_map = {
        "verify_current_email": f"""
        <h2 style="color: #0B3C5D; margin-top: 0;">Verify Your Current Email</h2>
        
        <p>You have requested to change your email address on Udyog Connect.</p>
        
        <p>To verify your current email, please use this OTP:</p>
        
        <div style="background: #f0f9ff; padding: 20px; border-radius: 8px; margin: 20px 0; text-align: center;">
            <div style="font-size: 32px; letter-spacing: 8px; font-weight: bold; color: #0B3C5D; font-family: monospace;">{otp}</div>
        </div>
        
        <p style="color: #666; font-size: 14px;">This OTP is valid for {OTP_VALIDITY_MINUTES} minutes.</p>
        
        <p style="color: #999; font-size: 12px;">If you did not request this change, please ignore this email or contact support.</p>
        """,
        "verify_new_email": f"""
        <h2 style="color: #0B3C5D; margin-top: 0;">Verify Your New Email</h2>
        
        <p>You are updating your email address on Udyog Connect.</p>
        
        <p>To verify your new email address, please use this OTP:</p>
        
        <div style="background: #f0fdf4; padding: 20px; border-radius: 8px; margin: 20px 0; text-align: center;">
            <div style="font-size: 32px; letter-spacing: 8px; font-weight: bold; color: #28a745; font-family: monospace;">{otp}</div>
        </div>
        
        <p style="color: #666; font-size: 14px;">This OTP is valid for {OTP_VALIDITY_MINUTES} minutes.</p>
        
        <p style="color: #999; font-size: 12px;">If you did not request this change, please ignore this email.</p>
        """,
        "verify_mobile_change": f"""
        <h2 style="color: #0B3C5D; margin-top: 0;">Verify Mobile Number Change</h2>
        
        <p>You have requested to change your mobile number on Udyog Connect.</p>
        
        <p>To verify this change, please use this OTP:</p>
        
        <div style="background: #fef3c7; padding: 20px; border-radius: 8px; margin: 20px 0; text-align: center;">
            <div style="font-size: 32px; letter-spacing: 8px; font-weight: bold; color: #f59e0b; font-family: monospace;">{otp}</div>
        </div>
        
        <p style="color: #666; font-size: 14px;">This OTP is valid for {OTP_VALIDITY_MINUTES} minutes.</p>
        
        <p style="color: #ef4444; font-size: 12px;">If you did not request this change, please secure your account immediately.</p>
        """
    }
    
    subject = subject_map.get(purpose, "Your OTP - Udyog Connect")
    body_html = body_html_map.get(purpose, f"""
        <h2 style="color: #0B3C5D; margin-top: 0;">Your OTP Code</h2>
        <div style="background: #f0f9ff; padding: 20px; border-radius: 8px; margin: 20px 0; text-align: center;">
            <div style="font-size: 32px; letter-spacing: 8px; font-weight: bold; color: #0B3C5D; font-family: monospace;">{otp}</div>
        </div>
        <p style="color: #666; font-size: 14px;">Valid for {OTP_VALIDITY_MINUTES} minutes.</p>
    """)
    
    html_content = _get_email_wrapper(body_html, subject)
    
    result = await send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content
    )
    
    if result.get("success"):
        logger.info(f"OTP email sent to {to_email} for {purpose}")
        return True
    else:
        logger.error(f"Failed to send OTP email to {to_email}: {result.get('error')}")
        return False

# OTP Request Models
class RequestEmailChangeStep1(BaseModel):
    """Step 1: Request OTP for current email verification"""
    model_config = {"populate_by_name": True}

class VerifyEmailChangeStep1(BaseModel):
    """Step 1: Verify current email OTP"""
    otp: str
    model_config = {"populate_by_name": True}

class RequestEmailChangeStep2(BaseModel):
    """Step 2: Request OTP for new email verification"""
    newEmail: str
    model_config = {"populate_by_name": True}

class VerifyEmailChangeStep2(BaseModel):
    """Step 2: Verify new email OTP and complete change"""
    newEmail: str
    otp: str
    model_config = {"populate_by_name": True}

class RequestMobileChange(BaseModel):
    """Request OTP for mobile change"""
    newMobile: str
    model_config = {"populate_by_name": True}

class VerifyMobileChange(BaseModel):
    """Verify OTP and complete mobile change"""
    newMobile: str
    otp: str
    model_config = {"populate_by_name": True}

# ============== EMAIL CHANGE ENDPOINTS (Two-Step) ==============

@api_router.post("/users/me/email-change/request-step1")
@limiter.limit("3/minute")
async def request_email_change_step1(request: Request, user: dict = Depends(require_auth)):
    """
    Step 1: Send OTP to current registered email
    """
    current_email = user.get("email")
    if not current_email:
        raise HTTPException(status_code=400, detail="No email associated with this account")
    
    # Check for existing pending request
    existing = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "email_change_step1",
        "verified": False,
        "expiresAt": {"$gt": datetime.now(timezone.utc)}
    })
    
    if existing:
        # Check if we can resend (rate limiting)
        if existing.get("last_sent_at"):
            time_since_last = datetime.now(timezone.utc) - existing["last_sent_at"]
            if time_since_last.total_seconds() < 60:
                raise HTTPException(
                    status_code=429, 
                    detail="Please wait 60 seconds before requesting another OTP"
                )
    
    # Generate OTP
    otp = generate_otp()
    otp_hash = hash_otp(otp)
    
    # Send OTP
    sent = await send_email_otp(current_email, otp, "verify_current_email")
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to send OTP. Please try again.")
    
    # Store OTP request
    await db.otp_requests.update_one(
        {"user_id": ObjectId(user["_id"]), "purpose": "email_change_step1"},
        {"$set": {
            "user_id": ObjectId(user["_id"]),
            "purpose": "email_change_step1",
            "otpHash": otp_hash,
            "attempts": 0,
            "verified": False,
            "expiresAt": datetime.now(timezone.utc) + timedelta(minutes=OTP_VALIDITY_MINUTES),
            "last_sent_at": datetime.now(timezone.utc),
            "createdAt": datetime.now(timezone.utc)
        }},
        upsert=True
    )
    
    # Mask email for display
    masked_email = current_email[:3] + "***" + current_email[current_email.index("@"):]
    
    return {
        "message": f"OTP sent to your registered email ({masked_email})",
        "expires_in_minutes": OTP_VALIDITY_MINUTES
    }

@api_router.post("/users/me/email-change/verify-step1")
async def verify_email_change_step1(
    request: VerifyEmailChangeStep1,
    user: dict = Depends(require_auth)
):
    """
    Step 1: Verify OTP sent to current email
    """
    otp_request = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "email_change_step1",
        "verified": False
    })
    
    if not otp_request:
        raise HTTPException(status_code=400, detail="No pending verification. Please request OTP first.")
    
    # Check expiry - use make_timezone_aware for MongoDB dates
    expires_at = make_timezone_aware(otp_request["expiresAt"])
    if expires_at and expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")
    
    # Check attempts
    if otp_request["attempts"] >= OTP_MAX_ATTEMPTS:
        raise HTTPException(status_code=400, detail="Maximum attempts exceeded. Please request a new OTP.")
    
    # Verify OTP
    if hash_otp(request.otp) != otp_request["otpHash"]:
        await db.otp_requests.update_one(
            {"_id": otp_request["_id"]},
            {"$inc": {"attempts": 1}}
        )
        remaining = OTP_MAX_ATTEMPTS - otp_request["attempts"] - 1
        raise HTTPException(
            status_code=400, 
            detail=f"Invalid OTP. {remaining} attempt(s) remaining."
        )
    
    # Mark as verified
    await db.otp_requests.update_one(
        {"_id": otp_request["_id"]},
        {"$set": {
            "verified": True,
            "verifiedAt": datetime.now(timezone.utc)
        }}
    )
    
    return {"message": "Current email verified successfully. You can now proceed to enter your new email."}

@api_router.post("/users/me/email-change/request-step2")
async def request_email_change_step2(
    request: RequestEmailChangeStep2,
    user: dict = Depends(require_auth)
):
    """
    Step 2: Send OTP to new email (requires Step 1 completion)
    """
    # Verify Step 1 was completed
    step1 = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "email_change_step1",
        "verified": True,
        "verifiedAt": {"$gt": datetime.now(timezone.utc) - timedelta(minutes=30)}  # Step 1 valid for 30 min
    })
    
    if not step1:
        raise HTTPException(
            status_code=400, 
            detail="Please complete Step 1 (verify current email) first."
        )
    
    new_email = request.newEmail.lower().strip()
    
    # Validate email format
    if "@" not in new_email or "." not in new_email:
        raise HTTPException(status_code=400, detail="Invalid email format")
    
    # Check if email already exists
    existing_user = await db.users.find_one({"email": new_email})
    if existing_user:
        raise HTTPException(status_code=400, detail="This email is already registered")
    
    # Check if same as current
    if new_email == user.get("email", "").lower():
        raise HTTPException(status_code=400, detail="New email must be different from current email")
    
    # Rate limiting
    existing = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "email_change_step2",
        "newEmail": new_email,
        "verified": False
    })
    
    if existing and existing.get("last_sent_at"):
        time_since_last = datetime.now(timezone.utc) - existing["last_sent_at"]
        if time_since_last.total_seconds() < 60:
            raise HTTPException(
                status_code=429, 
                detail="Please wait 60 seconds before requesting another OTP"
            )
    
    # Generate OTP
    otp = generate_otp()
    otp_hash = hash_otp(otp)
    
    # Send OTP to NEW email
    sent = await send_email_otp(new_email, otp, "verify_new_email")
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to send OTP. Please try again.")
    
    # Store OTP request
    await db.otp_requests.update_one(
        {"user_id": ObjectId(user["_id"]), "purpose": "email_change_step2"},
        {"$set": {
            "user_id": ObjectId(user["_id"]),
            "purpose": "email_change_step2",
            "newEmail": new_email,
            "otpHash": otp_hash,
            "attempts": 0,
            "verified": False,
            "expiresAt": datetime.now(timezone.utc) + timedelta(minutes=OTP_VALIDITY_MINUTES),
            "last_sent_at": datetime.now(timezone.utc),
            "createdAt": datetime.now(timezone.utc)
        }},
        upsert=True
    )
    
    # Mask email for display
    masked_email = new_email[:3] + "***" + new_email[new_email.index("@"):]
    
    return {
        "message": f"OTP sent to your new email ({masked_email})",
        "expires_in_minutes": OTP_VALIDITY_MINUTES
    }

@api_router.post("/users/me/email-change/verify-step2")
async def verify_email_change_step2(
    request: VerifyEmailChangeStep2,
    user: dict = Depends(require_auth)
):
    """
    Step 2: Verify OTP and complete email change
    """
    new_email = request.newEmail.lower().strip()
    
    otp_request = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "email_change_step2",
        "newEmail": new_email,
        "verified": False
    })
    
    if not otp_request:
        raise HTTPException(status_code=400, detail="No pending verification for this email.")
    
    # Check expiry - use make_timezone_aware for MongoDB dates
    expires_at = make_timezone_aware(otp_request["expiresAt"])
    if expires_at and expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")
    
    # Check attempts
    if otp_request["attempts"] >= OTP_MAX_ATTEMPTS:
        raise HTTPException(status_code=400, detail="Maximum attempts exceeded. Please request a new OTP.")
    
    # Verify OTP
    if hash_otp(request.otp) != otp_request["otpHash"]:
        await db.otp_requests.update_one(
            {"_id": otp_request["_id"]},
            {"$inc": {"attempts": 1}}
        )
        remaining = OTP_MAX_ATTEMPTS - otp_request["attempts"] - 1
        raise HTTPException(
            status_code=400, 
            detail=f"Invalid OTP. {remaining} attempt(s) remaining."
        )
    
    # Double-check email not taken
    existing_user = await db.users.find_one({"email": new_email})
    if existing_user:
        raise HTTPException(status_code=400, detail="This email is already registered")
    
    # Update user email
    old_email = user.get("email")
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": {
            "email": new_email,
            "emailVerified": True,  # New email is now verified
            "updatedAt": datetime.now(timezone.utc)
        }}
    )
    
    # Clean up OTP requests
    await db.otp_requests.delete_many({
        "user_id": ObjectId(user["_id"]),
        "purpose": {"$in": ["email_change_step1", "email_change_step2"]}
    })
    
    logger.info(f"Email changed for user {user['_id']}: {old_email} -> {new_email}")
    
    return {
        "message": "Email updated successfully",
        "newEmail": new_email,
        "requiresRelogin": True
    }

# ============== MOBILE CHANGE ENDPOINTS (Single-Step) ==============

@api_router.post("/users/me/mobile-change/request")
async def request_mobile_change(
    request: RequestMobileChange,
    user: dict = Depends(require_auth)
):
    """
    Request OTP for mobile number change (sent to registered email)
    """
    current_email = user.get("email")
    if not current_email:
        raise HTTPException(status_code=400, detail="No email associated with this account")
    
    new_mobile = request.newMobile.strip()
    
    # Basic validation
    if len(new_mobile) < 10:
        raise HTTPException(status_code=400, detail="Invalid mobile number format")
    
    # Check if same as current
    if new_mobile == user.get("phone", ""):
        raise HTTPException(status_code=400, detail="New mobile must be different from current mobile")
    
    # Check for existing pending request with rate limiting
    existing = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "mobile_change",
        "verified": False
    })
    
    if existing and existing.get("last_sent_at"):
        time_since_last = datetime.now(timezone.utc) - existing["last_sent_at"]
        if time_since_last.total_seconds() < 60:
            raise HTTPException(
                status_code=429, 
                detail="Please wait 60 seconds before requesting another OTP"
            )
    
    # Generate OTP
    otp = generate_otp()
    otp_hash = hash_otp(otp)
    
    # Send OTP to REGISTERED EMAIL (not mobile)
    sent = await send_email_otp(current_email, otp, "verify_mobile_change")
    if not sent:
        raise HTTPException(status_code=500, detail="Failed to send OTP. Please try again.")
    
    # Store OTP request
    await db.otp_requests.update_one(
        {"user_id": ObjectId(user["_id"]), "purpose": "mobile_change"},
        {"$set": {
            "user_id": ObjectId(user["_id"]),
            "purpose": "mobile_change",
            "newMobile": new_mobile,
            "otpHash": otp_hash,
            "attempts": 0,
            "verified": False,
            "expiresAt": datetime.now(timezone.utc) + timedelta(minutes=OTP_VALIDITY_MINUTES),
            "last_sent_at": datetime.now(timezone.utc),
            "createdAt": datetime.now(timezone.utc)
        }},
        upsert=True
    )
    
    # Mask email for display
    masked_email = current_email[:3] + "***" + current_email[current_email.index("@"):]
    
    return {
        "message": f"OTP sent to your registered email ({masked_email})",
        "expires_in_minutes": OTP_VALIDITY_MINUTES
    }

@api_router.post("/users/me/mobile-change/verify")
async def verify_mobile_change(
    request: VerifyMobileChange,
    user: dict = Depends(require_auth)
):
    """
    Verify OTP and complete mobile number change
    """
    new_mobile = request.newMobile.strip()
    
    otp_request = await db.otp_requests.find_one({
        "user_id": ObjectId(user["_id"]),
        "purpose": "mobile_change",
        "newMobile": new_mobile,
        "verified": False
    })
    
    if not otp_request:
        raise HTTPException(status_code=400, detail="No pending verification for this mobile number.")
    
    # Check expiry - use make_timezone_aware for MongoDB dates
    expires_at = make_timezone_aware(otp_request["expiresAt"])
    if expires_at and expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="OTP has expired. Please request a new one.")
    
    # Check attempts
    if otp_request["attempts"] >= OTP_MAX_ATTEMPTS:
        raise HTTPException(status_code=400, detail="Maximum attempts exceeded. Please request a new OTP.")
    
    # Verify OTP
    if hash_otp(request.otp) != otp_request["otpHash"]:
        await db.otp_requests.update_one(
            {"_id": otp_request["_id"]},
            {"$inc": {"attempts": 1}}
        )
        remaining = OTP_MAX_ATTEMPTS - otp_request["attempts"] - 1
        raise HTTPException(
            status_code=400, 
            detail=f"Invalid OTP. {remaining} attempt(s) remaining."
        )
    
    # Update user mobile
    old_mobile = user.get("phone")
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": {
            "phone": new_mobile,
            "updatedAt": datetime.now(timezone.utc)
        }}
    )
    
    # Clean up OTP request
    await db.otp_requests.delete_one({"_id": otp_request["_id"]})
    
    logger.info(f"Mobile changed for user {user['_id']}: {old_mobile} -> {new_mobile}")
    
    return {
        "message": "Mobile number updated successfully",
        "newMobile": new_mobile
    }



# ============== ACCOUNT DELETION ENDPOINTS ==============

class DeleteAccountRequest(BaseModel):
    reason: Optional[str] = None
    confirmation: bool = False


# Marker written on a listing this account lifecycle hid. It is the record of
# the prior publication state: only rows that were publicly active before the
# deletion carry it, and restoration keys off it.
ACCOUNT_DELETION_UNPUBLISH_REASON = "account_deleted"


async def _hide_listings_of_deleted_account(db, seller_oid) -> int:
    """Move this seller's publicly exposable listings to "inactive".

    Only rows that are genuinely publicly active are touched: `status` must
    already be "active" AND `isActive` must be True. `isActive: False` on an
    "active" row means the listing is already deactivated, so the deletion must
    leave it alone - otherwise it would receive the deletion marker and be
    republished by a later restore, undoing a deactivation nobody asked to undo.
    Drafts, inactive, paused and archived rows keep exactly the state they had
    before the deletion, so restoration puts back only the rows this deletion hid
    and never publishes a listing that was not publicly active.

    Public visibility is decided only by `services.publication_eligibility`
    (seller ``gst.verified == True`` plus an active, active-flagged listing).
    ``accountStatus`` is deliberately NOT a visibility rule, so the deletion is
    made visible by unpublishing the rows here - the canonical listing predicate
    then excludes them. This function records intent for restoration and is
    idempotent, so a repeated or retried deletion re-applies it safely.

    It is the ONLY thing that removes the listing from public discovery: the
    caller must therefore treat a failure here as a failure of the deletion,
    not as a best-effort side effect (see `delete_account`).
    """
    result = await db.sellerListings.update_many(
        {"sellerId": seller_oid, "status": "active", "isActive": True},
        {"$set": {
            "status": "inactive",
            "unpublishedReason": ACCOUNT_DELETION_UNPUBLISH_REASON,
            "unpublishedAt": datetime.now(timezone.utc),
        }},
    )
    if result.modified_count > 0:
        await _enqueue_seo_refresh(db, seller_oid, "seller_account_deleted")
    return result.modified_count


async def _republish_listings_after_account_restore(db, seller_oid) -> int:
    """Undo exactly what `_hide_listings_of_deleted_account` did, and nothing else.

    The `unpublishedReason` marker is the preserved prior state: only rows this
    account's deletion hid carry it, so drafts and rows that were inactive
    before the deletion stay untouched. Only the listing's own status is
    restored; public visibility is still decided at read time by
    `services.publication_eligibility` (seller ``gst.verified == True`` plus an
    active, active-flagged listing - seller approval, account status and SEO
    state are NOT visibility rules), so an ineligible seller is restored to
    their own listing state without ever becoming publicly visible. Idempotent,
    so a retried restore is safe.
    """
    # `status: "inactive"` is part of the identity of a row the deletion hid:
    # `_hide_listings_of_deleted_account` only ever writes that state together
    # with the marker. A row that was moved on afterwards (paused or archived by
    # an operator while the account was deleted) still carries the marker, so
    # keying on the marker alone would silently undo that later decision. The
    # restore therefore only reverts rows still sitting in the state the
    # deletion left them in.
    result = await db.sellerListings.update_many(
        {
            "sellerId": seller_oid,
            "unpublishedReason": ACCOUNT_DELETION_UNPUBLISH_REASON,
            "status": "inactive",
        },
        {"$set": {
            "status": "active",
            "unpublishedReason": None,
            "unpublishedAt": None,
            "republishedAt": datetime.now(timezone.utc),
        }},
    )
    if result.modified_count > 0:
        await _enqueue_seo_refresh(db, seller_oid, "seller_account_restored")
    return result.modified_count


async def _enqueue_seo_refresh(db, seller_oid, reason: str) -> None:
    """Queue an SEO refresh for a seller whose listings just changed.

    Derived data, same rule as ``_refresh_seller_city_counts``: a queue failure
    must never fail the account lifecycle write that already succeeded. The SEO
    worker reconciles from the listing collection, so a dropped enqueue only
    delays a refresh rather than losing state.
    """
    try:
        from services.seo_refresh_queue import enqueue_for_seller

        await enqueue_for_seller(db, seller_oid, reason)
    except Exception as exc:  # noqa: BLE001 - never break the caller
        logger.warning("SEO refresh enqueue failed for seller %s: %s", seller_oid, exc)


async def _refresh_seller_city_counts(db, seller_oid, previous=None) -> None:
    """Recompute the affected activeSellerCities records after a seller event.

    Best effort: the counter is derived data that the admin rebuild reconciles,
    so a failure here must never fail the operation that changed a listing.
    """
    try:
        from services.seller_location_service import create_seller_location_service
        await create_seller_location_service(db).refresh_counts_for_seller(
            seller_oid, previous
        )
    except Exception as exc:  # noqa: BLE001 - never break the caller
        logger.warning(
            "activeSellerCities refresh failed for seller %s: %s", seller_oid, exc
        )


@api_router.post("/users/me/delete")
async def delete_account(
    request: DeleteAccountRequest,
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """
    Soft delete user account (Safe Delete)
    - Account is disabled but data is preserved
    - User cannot login
    - Listings are unpublished
    - Reversible for 30 days
    """
    # Check if credentials are provided
    if not credentials:
        raise HTTPException(status_code=401, detail="Authentication required")
    
    # Get user directly without deleted check (same fail-closed, revocation-checked verifier)
    token = credentials.credentials
    decoded_token = await verify_firebase_token(token)
    firebaseUid = decoded_token['uid']
    
    user = await db.users.find_one({"firebaseUid": firebaseUid})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    
    if not request.confirmation:
        raise HTTPException(status_code=400, detail="Please confirm account deletion")
    
    # Check if already deleted. A repeated call must not be a dead end: an
    # earlier attempt may have stopped between marking the account and updating
    # its listings, so the listing lifecycle is re-applied before the existing
    # response is returned unchanged.
    #
    # If that re-application fails, the retry has NOT converged and must not say
    # it did: the account is already deleted, so this is the user's only way to
    # finish the job and a silent failure here would leave listings publicly
    # visible for good.
    if user.get("accountStatus") == "deleted":
        try:
            retried = await _hide_listings_of_deleted_account(db, ObjectId(user["_id"]))
        except Exception:
            logger.exception(
                "Retried deletion of user %s could not unpublish its listings; "
                "the account remains deleted with publicly visible listings.",
                user["_id"],
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Account is deactivated but its listings could not be "
                    "unpublished. Please retry."
                ),
            )
        await _refresh_seller_city_counts(db, ObjectId(user["_id"]))
        logger.info(
            "Retried deletion of user %s healed %s listing(s)", user["_id"], retried
        )
        raise HTTPException(status_code=400, detail="Account is already deactivated")
    
    # Seller identity for the lifecycle checks below: the `seller` role is
    # authoritative and the compatibility `isSeller` flag is accepted as an
    # additional signal, but a flag that contradicts the roles cannot grant
    # seller authorization anywhere else, so it is only used to keep legacy
    # flag-only accounts protected.
    from services.account.account_type import is_seller_account
    is_seller_account_flag = is_seller_account(user) or bool(user.get("isSeller"))

    # Check if seller has active confirmed deals
    if is_seller_account_flag:
        active_deals = await db.inquiries.count_documents({
            "sellerId": ObjectId(user["_id"]),
            "status": "confirmed",
            "createdAt": {"$gte": datetime.now(timezone.utc) - timedelta(days=30)}
        })
        if active_deals > 0:
            raise HTTPException(
                status_code=400, 
                detail=f"Cannot delete account: You have {active_deals} active confirmed deal(s). Please resolve them first."
            )
    
    # Unpublish this seller's publicly active listings BEFORE the account is
    # marked deleted.
    #
    # Ordering is load-bearing. Deleting the account is NOT itself a public
    # visibility rule (see `services.publication_eligibility.
    # seller_visibility_gates`, the nine public conditions): the ONLY thing that
    # removes these listings from public discovery is this unpublish. Doing it first means a failure
    # here aborts the request while the account is still active, so the user can
    # simply retry. The previous order (account first) left a deleted,
    # non-loginable account whose listings were still publicly visible, with no
    # self-service way to finish the job.
    #
    # The write is idempotent - it matches only rows still in status "active" -
    # so the already-deleted retry path re-applies it safely.
    listings_hidden = await _hide_listings_of_deleted_account(
        db, ObjectId(user["_id"])
    )

    # Soft delete the account
    deletion_data = {
        "accountStatus": "deleted",
        "isActive": False,
        "canLogin": False,
        "deletedAt": datetime.now(timezone.utc),
        "deletionReason": request.reason,
        "updatedAt": datetime.now(timezone.utc)
    }
    
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": deletion_data}
    )
    
    # Derived data only once the listing write has succeeded: the seller's city
    # no longer has a public listing from this account. Best effort by design.
    await _refresh_seller_city_counts(db, ObjectId(user["_id"]))
    
    logger.info(
        f"Account soft-deleted: user_id={user['_id']}, email={user.get('email')}, "
        f"listings_hidden={listings_hidden}"
    )
    
    return {
        "message": "Account deactivated successfully",
        "can_restore_until": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        "note": "Your account will be fully deactivated after 30 days. You can restore it by logging in within this period."
    }

@api_router.post("/users/me/restore")
async def restore_account(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """
    Restore a soft-deleted account within 30-day grace period
    """
    # Check if credentials are provided
    if not credentials:
        raise HTTPException(status_code=401, detail="Authentication required")
    
    token = credentials.credentials
    decoded_token = await verify_firebase_token(token)
    firebaseUid = decoded_token['uid']
    
    user = await db.users.find_one({"firebaseUid": firebaseUid})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    
    if user.get("accountStatus") != "deleted":
        # A repeated call must not be a dead end either: an interrupted restore
        # leaves the account active with rows still marked by its deletion, and
        # re-applying the republish heals that. Only an ACTIVE account is
        # healed - an archived, suspended or banned account must never have
        # listings republished.
        if user.get("accountStatus") == "active":
            healed = await _republish_listings_after_account_restore(db, ObjectId(user["_id"]))
            if healed:
                logger.warning(
                    "Restore healed %s listing(s) left unpublished by an interrupted restore for user %s",
                    healed, user["_id"],
                )
        raise HTTPException(status_code=400, detail="Account is not deactivated")
    
    deleted_at = make_timezone_aware(user.get("deletedAt"))
    if not deleted_at:
        raise HTTPException(status_code=400, detail="Cannot restore account - invalid state")
    
    # Check grace period
    grace_period_end = deleted_at + timedelta(days=30)
    if datetime.now(timezone.utc) > grace_period_end:
        raise HTTPException(
            status_code=400, 
            detail="Grace period has expired. Account cannot be restored."
        )
    
    # Restore the account
    restore_data = {
        "accountStatus": "active",
        "isActive": True,
        "canLogin": True,
        "deletedAt": None,
        "deletionReason": None,
        "restoredAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc)
    }
    
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": restore_data}
    )
    
    # Republish exactly the listings this account's deletion hid. Not gated on
    # the compatibility `isSeller` flag and not a blanket republish: the query
    # is scoped to this account's sellerId AND to the rows the deletion marked,
    # so drafts and previously inactive rows stay as they were. Public
    # visibility still goes through services.publication_eligibility.
    #
    # Unlike deletion, the account write comes first here and that ordering is
    # safe: a failure below leaves an active account whose listings are still
    # unpublished - under-delivery, never a hidden-but-public listing - and the
    # next restore call heals it (see `_republish_listings_after_account_restore`
    # for why the retry converges). Surfaced loudly so the admin/user knows the
    # restore is only partly applied rather than silently returning success.
    try:
        await _republish_listings_after_account_restore(db, ObjectId(user["_id"]))
    except Exception:
        logger.exception(
            "Restore of user %s republished no listings; account is active but its "
            "listings are still unpublished. A repeat restore retries this step.",
            user["_id"],
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Account reactivated but its listings could not be republished. "
                "Please retry the restore."
            ),
        )
    # The seller's city has active listings again (derived data, best effort).
    await _refresh_seller_city_counts(db, ObjectId(user["_id"]))
    
    logger.info(f"Account restored: user_id={user['_id']}, email={user.get('email')}")
    
    return {
        "message": "Account restored successfully",
        "status": "active"
    }

# ============== ADMIN - DELETED ACCOUNTS MANAGEMENT ==============

@api_router.get("/admin/deleted-accounts")
async def get_deleted_accounts(admin: dict = Depends(require_admin)):
    """Get list of deleted accounts (admin only)"""
    pipeline = [
        {"$match": {"accountStatus": {"$in": ["deleted", "archived"]}}},
        {"$project": {
            "_id": 1,
            "email": 1,
            "businessName": 1,
            "phone": 1,
            "city": 1,
            "state": 1,
            "isSeller": 1,
            "gstNumber": 1,
            "gstStatus": 1,
            "accountStatus": 1,
            "deletedAt": 1,
            "deletionReason": 1,
            "createdAt": 1,
            "grace_period_remaining": {
                "$cond": {
                    "if": {"$and": [
                        {"$eq": ["$accountStatus", "deleted"]},
                        {"$ne": ["$deletedAt", None]}
                    ]},
                    "then": {
                        "$subtract": [
                            {"$add": ["$deletedAt", 30 * 24 * 60 * 60 * 1000]},  # 30 days in ms
                            "$$NOW"
                        ]
                    },
                    "else": 0
                }
            }
        }},
        {"$sort": {"deletedAt": -1}}
    ]
    
    accounts = await db.users.aggregate(pipeline).to_list(100)
    
    # Process and add computed fields
    for account in accounts:
        deleted_at = make_timezone_aware(account.get("deletedAt"))
        if deleted_at and account.get("accountStatus") == "deleted":
            grace_end = deleted_at + timedelta(days=30)
            account["can_restore"] = datetime.now(timezone.utc) < grace_end
            account["grace_expires_at"] = grace_end.isoformat()
        else:
            account["can_restore"] = False
            account["grace_expires_at"] = None
    
    return serialize_doc(accounts)

@api_router.post("/admin/deleted-accounts/{user_id}/restore")
async def admin_restore_deleted_account(user_id: str, admin: dict = Depends(require_admin)):
    """Admin restores a deleted account"""
    try:
        user = await db.users.find_one({"_id": ObjectId(user_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid user ID format")
    
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if user.get("accountStatus") not in ["deleted", "archived"]:
        raise HTTPException(status_code=400, detail="Account is not deactivated")
    
    # Restore the account
    restore_data = {
        "accountStatus": "active",
        "isActive": True,
        "canLogin": True,
        "deletedAt": None,
        "deletionReason": None,
        "restoredAt": datetime.now(timezone.utc),
        "restoredBy": str(admin["_id"]),
        "updatedAt": datetime.now(timezone.utc)
    }
    
    await db.users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": restore_data}
    )
    
    # Republish exactly the listings this account's deletion hid. Same helper as
    # the self-service restore, so both admin paths and the user path agree and
    # stay idempotent. A failure is surfaced instead of being reported as a
    # completed restore; the account is already active, so retrying heals it.
    try:
        await _republish_listings_after_account_restore(db, ObjectId(user_id))
    except Exception:
        logger.exception(
            "Admin restore of user %s republished no listings; account is active "
            "but its listings are still unpublished. A repeat restore retries this step.",
            user_id,
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "Account reactivated but its listings could not be republished. "
                "Please retry the restore."
            ),
        )
    await _refresh_seller_city_counts(db, ObjectId(user_id))
    
    logger.info(f"Admin {admin['email']} restored account: user_id={user_id}")
    
    return {"message": "Account restored by admin", "status": "active"}

@api_router.post("/admin/deleted-accounts/{user_id}/archive")
async def admin_archive_deleted_account(user_id: str, admin: dict = Depends(require_admin)):
    """Admin permanently archives an account (manual only, no auto-delete)"""
    try:
        user = await db.users.find_one({"_id": ObjectId(user_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid user ID format")
    
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if user.get("accountStatus") != "deleted":
        raise HTTPException(status_code=400, detail="Only deleted accounts can be archived")
    
    # Archive the account (still soft, never hard delete)
    await db.users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {
            "accountStatus": "archived",
            "archivedAt": datetime.now(timezone.utc),
            "archivedBy": str(admin["_id"]),
            "updatedAt": datetime.now(timezone.utc)
        }}
    )
    
    logger.info(f"Admin {admin['email']} archived account: user_id={user_id}")
    
    return {"message": "Account archived permanently", "status": "archived"}


# ============== CATEGORY ENDPOINTS ==============

@api_router.get("/categories")
async def get_categories():
    """
    SSOT: sellerListings is the SINGLE SOURCE OF TRUTH.
    Returns categories that have at least 1 publicly listed product.

    listingCount counts only listings whose product is publicly visible under the
    shared publication policy (publicly_listed_product_ids), so it agrees with
    /api/products and product detail. Raw active listings are not counted.
    """
    from services.publication_eligibility import (
        publicly_listed_product_ids,
        publishable_seller_match,
        with_product_visibility,
    )
    listed_ids = await publicly_listed_product_ids(db)
    if not listed_ids:
        return []
    visible_ids = [p["_id"] for p in await db.products.find(
        with_product_visibility({"_id": {"$in": listed_ids}}), {"_id": 1}
    ).to_list(None)]
    if not visible_ids:
        return []
    pipeline = [
        # Only listings of publicly visible products
        {"$match": {
            "status": "active",
            "isActive": True,
            "categoryId": {"$ne": None},
            "productId": {"$in": visible_ids}
        }},
        # Group by categoryId from listing.
        # listingCount is UNCHANGED from d878cd0: it counts listings whose
        # product is publicly visible under the shared publication policy.
        {"$group": {
            "_id": "$categoryId",
            "listingCount": {"$sum": 1}
        }},
        # Lookup category details
        {"$lookup": {
            "from": "categories",
            "localField": "_id",
            "foreignField": "_id",
            "as": "category"
        }},
        {"$unwind": "$category"},
        # Final shape. Category active-state is deliberately NOT a filter: an inactive
        # category must not hide a published product from the public catalog.
        {"$project": {
            "_id": {"$toString": "$_id"},
            "name": "$category.name",
            "slug": "$category.slug",
            "description": "$category.description",
            "icon": "$category.icon",
            "image": "$category.image",
            "listingCount": 1
        }},
        {"$sort": {"name": 1}}
    ]
    
    categories = await db.sellerListings.aggregate(pipeline).to_list(100)

    # ---------------------------------------------------------------------
    # productCount (2026-12-19 correction, second revision).
    #
    # productCount must be the number of DISTINCT products this category
    # actually shows, i.e. the same set /api/products?categoryId= returns.
    # It is therefore computed in its own aggregation rather than picked up
    # from the pipeline above, and it applies the SAME two halves of the
    # public visibility policy:
    #
    #   * the product half: productId must be in `visible_ids`, the shared
    #     publicly-visible product set (product exists and is not
    #     soft-deleted), exactly as before;
    #   * the SELLER half: THIS listing's own seller must satisfy the public
    #     publication policy, enforced with the canonical
    #     `publishable_seller_match` predicate. Nothing is duplicated,
    #     simplified or reordered here.
    #
    # Why the seller half is required: `visible_ids` is a GLOBAL set - a
    # product qualifies if ANY of its listings is public. Without the
    # per-listing seller test, a product that is public through another
    # category would be counted here even though this category's own listing
    # comes from an ineligible seller, and /api/products?categoryId=<here>
    # returns nothing. That discrepancy could mark an empty category page
    # indexable.
    #
    # listingCount deliberately keeps the original, wider semantics above and
    # is not derived from this aggregation.
    # ---------------------------------------------------------------------
    counts_pipeline = [
        {"$match": {
            "status": "active",
            "isActive": True,
            "categoryId": {"$ne": None},
            "productId": {"$in": visible_ids}
        }},
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller"
        }},
        {"$unwind": "$seller"},
        # Shared publication predicate, unchanged and un-reordered.
        {"$match": publishable_seller_match("seller")},
        {"$group": {
            "_id": "$categoryId",
            # $addToSet collapses duplicate listings of the same product, so
            # this is a DISTINCT product count within the category.
            "productIds": {"$addToSet": "$productId"}
        }},
    ]
    product_counts = {
        row["_id"]: len(row.get("productIds") or [])
        for row in await db.sellerListings.aggregate(counts_pipeline).to_list(None)
    }
    for category in categories:
        category["productCount"] = product_counts.get(ObjectId(category["_id"]), 0)

    # P1 (2026-12-19): derive a canonical slug where the category document has
    # none. Additive only — a persisted slug always wins, nothing is written
    # back to the database, and no product/listing/seller field is touched.
    # Without this, categories with no stored slug resolve to an ObjectId URL
    # and are excluded from the sitemap, which left zero indexable categories.
    from services.category_slug_service import assign_category_slugs
    return assign_category_slugs(categories)

@api_router.get("/categories/all")
async def get_all_categories():
    """Get all categories (for admin/vendor listing creation)"""
    # Categories must be active AND not soft-deleted
    # SSOT: Use isActive (camelCase) - exclude if False
    categories = await db.categories.find({
        "isActive": {"$ne": False}
    }).sort("name", 1).to_list(100)  # Sort by name ascending
    
    # Normalize field names for frontend compatibility
    result = []
    for cat in categories:
        serialized = serialize_mongo_doc(cat)
        serialized['isActive'] = True  # Only active categories reach here
        result.append(serialized)

    # P1 (2026-12-19 correction): same read-time slug derivation as
    # /categories and /categories/public, so a category that currently has NO
    # publicly visible products still has a canonical URL. Without this the
    # category page cannot resolve such a category and would 404 instead of
    # serving 200 with `noindex, follow`. Additive only: no database write, a
    # persisted slug wins, and no category is added to or removed from this
    # response.
    from services.category_slug_service import assign_category_slugs
    return assign_category_slugs(result)


@api_router.get("/categories/public")
async def get_public_categories():
    """
    SSOT: sellerListings is the SINGLE SOURCE OF TRUTH.
    
    Categories are visible ONLY if they have publicly visible products.
    productCount = unique publicly visible products
    listingCount = listings of publicly visible products (shared publication policy)
    
    Uses listing.categoryId directly (NOT product.categoryId)
    """
    from services.publication_eligibility import publicly_listed_product_ids, with_product_visibility
    listed_ids = await publicly_listed_product_ids(db)
    visible_ids = [p["_id"] for p in await db.products.find(
        with_product_visibility({"_id": {"$in": listed_ids}}), {"_id": 1}
    ).to_list(None)] if listed_ids else []
    pipeline = [
        # Stage 1: Only listings of publicly visible products (shared publication policy).
        {"$match": {
            "status": "active",
            "isActive": True,
            "categoryId": {"$ne": None},  # Must have categoryId
            "productId": {"$in": visible_ids}
        }},
        # Stage 2: Group by categoryId directly from listing
        {"$group": {
            "_id": "$categoryId",
            "productIds": {"$addToSet": "$productId"},
            "listingCount": {"$sum": 1}
        }},
        # Stage 3: Calculate product count
        {"$addFields": {
            "productCount": {"$size": "$productIds"}
        }},
        # Stage 4: Lookup category details
        {"$lookup": {
            "from": "categories",
            "localField": "_id",
            "foreignField": "_id",
            "as": "category"
        }},
        # Stage 5: Unwind category
        {"$unwind": "$category"},
        # Category active-state is not a public product filter: an inactive category
        # must not hide a published product from the catalog.
        # Final shape
        {"$project": {
            "_id": {"$toString": "$_id"},
            "name": "$category.name",
            "slug": "$category.slug",
            "image": "$category.image",
            "icon": "$category.icon",
            # P1 (2026-12-19 final review, item 3): pass the category's own
            # stored description through so the category page can render real
            # category-specific copy instead of template boilerplate only.
            # Null when the category stores none; never invented here.
            "description": "$category.description",
            "productCount": 1,
            "listingCount": 1
        }},
        {"$sort": {"name": 1}}
    ]
    
    categories_raw = await db.sellerListings.aggregate(pipeline).to_list(100)

    # productCount (2026-12-19 correction): the SAME listing-level eligibility
    # rule /api/categories now applies, so this endpoint - which is what the
    # category PAGE reads - and the sitemap builder (which reads /api/categories)
    # reach an identical indexability decision for every category.
    #
    # listingCount above keeps its original, wider semantics: a listing of a
    # publicly visible product. Only productCount is narrowed to products this
    # category actually shows, i.e. /api/products?categoryId=.
    from services.publication_eligibility import publishable_seller_match
    counts_pipeline = [
        {"$match": {
            "status": "active",
            "isActive": True,
            "categoryId": {"$ne": None},
            "productId": {"$in": visible_ids}
        }},
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller"
        }},
        {"$unwind": "$seller"},
        # Shared publication predicate, unchanged and un-reordered.
        {"$match": publishable_seller_match("seller")},
        {"$group": {"_id": "$categoryId", "productIds": {"$addToSet": "$productId"}}},
    ]
    product_counts = {
        row["_id"]: len(row.get("productIds") or [])
        for row in await db.sellerListings.aggregate(counts_pipeline).to_list(None)
    }
    for category in categories_raw:
        category["productCount"] = product_counts.get(ObjectId(category["_id"]), 0)

    logger.info(f"[SSOT Categories] Found {len(categories_raw)} categories from active listings")
    for cat in categories_raw[:5]:
        logger.info(f"  - {cat.get('name')}: {cat.get('productCount')} products, {cat.get('listingCount')} listings")

    # P1 (2026-12-19): same additive slug derivation as /categories, so the
    # category pages and the sitemap agree on one canonical address per
    # category. Persisted slugs win; nothing is written back.
    from services.category_slug_service import assign_category_slugs
    return assign_category_slugs(categories_raw)



@api_router.get("/admin/debug/category-listings/{category_id}")
async def debug_category_listings(category_id: str, user: dict = Depends(require_admin)):
    """
    Debug endpoint to diagnose category visibility issues.
    Shows why a category might appear in dropdown but show no products in the page.
    """
    try:
        cat_oid = ObjectId(category_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid category ID")
    
    # Get category info
    category = await db.categories.find_one({"_id": cat_oid})
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    
    # Get all products in this category
    products = await db.products.find({"categoryId": cat_oid}).to_list(100)
    product_ids = [p["_id"] for p in products]
    
    # Get all listings for these products
    listings = await db.sellerListings.find({
        "productId": {"$in": product_ids}
    }).to_list(1000)
    
    # Get active listings
    active_listings = [l for l in listings if l.get("status") == "active"]
    
    # Analyze issues
    issues = []
    
    for product in products:
        product_listings = [l for l in listings if l.get("productId") == product["_id"]]
        active_product_listings = [l for l in product_listings if l.get("status") == "active"]
        
        if not product_listings:
            issues.append(f"Product '{product.get('name')}' has NO seller listings")
        elif not active_product_listings:
            issues.append(f"Product '{product.get('name')}' has {len(product_listings)} listings but NONE are active (status != 'active')")
    
    return {
        "category": {
            "_id": str(category["_id"]),
            "name": category.get("name"),
            "isActive": category.get("isActive", True)
        },
        "summary": {
            "totalProducts": len(products),
            "totalListings": len(listings),
            "activeListings": len(active_listings),
            "productsWithActiveListings": len([p for p in products if any(
                l.get("productId") == p["_id"] and l.get("status") == "active" for l in listings
            )])
        },
        "issues": issues,
        "products": [
            {
                "_id": str(p["_id"]),
                "name": p.get("name"),
                "isActive": p.get("isActive", True),
                "listingCount": len([l for l in listings if l.get("productId") == p["_id"]]),
                "activeListingCount": len([l for l in listings if l.get("productId") == p["_id"] and l.get("status") == "active"])
            }
            for p in products
        ]
    }


# ============== PRODUCT ENDPOINTS ==============

@api_router.post("/admin/products/legacy")
async def create_product_legacy(product: ProductCreate):
    """
    DEPRECATED: Legacy product creation endpoint.
    Use POST /admin/products with AdminProductCreate model instead.
    This endpoint is kept for backward compatibility only.
    """
    # Initialize identity service
    identity_service = ProductIdentityService(db)
    
    # Verify category exists
    category = await db.categories.find_one({"_id": ObjectId(product.category_id)})
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    
    # Build specs from spec_schema for identity hash
    spec_fields = {}
    if product.spec_schema:
        for spec in product.spec_schema:
            key = spec.key if spec.key else spec.name
            spec_fields[key] = ""  # Empty placeholder
    
    # Check for duplicate using identity signature
    spec_hash = identity_service.generate_spec_hash(spec_fields)
    normalized_specs = identity_service.normalize_specifications(spec_fields)
    
    existing_product = await identity_service.find_existing_product(
        name=product.name,
        category_id=product.category_id,
        spec_template_id=None,
        specifications=spec_fields
    )
    
    if existing_product:
        logger.info(f"[Legacy] Product identity match found: {existing_product['_id']} for {product.name}")
        return {
            "message": "Product with this identity already exists",
            "product": existing_product,
            "isExisting": True,
            **existing_product  # Include product fields at root for backward compatibility
        }
    
    # Convert spec_schema to dict format for storage
    spec_schema_dicts = [spec.dict() for spec in product.spec_schema] if product.spec_schema else []
    
    from datetime import timezone as tz
    now = datetime.now(tz.utc)
    
    prod_doc = {
        "_id": ObjectId(),
        "categoryId": ObjectId(product.category_id),
        "family": product.family,
        "variant": product.variant,
        "name": product.name,
        "description": product.description,
        "unit": product.unit,
        "standardParameters": product.standard_parameters,  # Legacy
        "specSchema": spec_schema_dicts,  # New locked technical specs
        # Product Identity Governance fields
        "normalized_spec_hash": spec_hash,
        "normalizedSpecs": normalized_specs,
        "status": "active",
        "createdAt": now,
        "updatedAt": now,
        "active": True
    }
    
    try:
        await db.products.insert_one(prod_doc)
        # Queue SEO for the new product. Never fails the create.
        from services.seo_refresh_queue import enqueue_for_product as _enqueue_seo_product
        await _enqueue_seo_product(db, prod_doc["_id"], "product_created")
        logger.info(f"[Legacy] Created product: {product.name} (hash: {spec_hash[:8]}...)")
        return serialize_doc(prod_doc)
    except Exception as e:
        if "duplicate key error" in str(e).lower() or "E11000" in str(e):
            existing = await identity_service.find_existing_product(
                name=product.name,
                category_id=product.category_id,
                spec_template_id=None,
                specifications=spec_fields
            )
            if existing:
                return existing
        raise

@api_router.get("/products")
async def get_products(
    category_id: Optional[str] = Query(None, alias="categoryId"),  # Support both snake_case and camelCase
):
    """
    SSOT: sellerListings is the SINGLE SOURCE OF TRUTH.
    
    Get products that have at least 1 ACTIVE seller listing.
    Categories are visible ONLY based on listing's categoryId field.
    """
    logger.info(f"[Products API] Request with categoryId={category_id}")
    from services.publication_eligibility import product_visibility_stage, publishable_seller_match
    # Listing rule matches publicly_listed_product_ids / listing_is_publishable:
    # status active AND isActive is True (a missing isActive is not publishable).
    base_match = {
        "status": "active",
        "isActive": True,
    }
    
    # SSOT: Filter by listing's categoryId BEFORE grouping
    if category_id:
        try:
            base_match["categoryId"] = ObjectId(category_id)
            logger.info(f"[Products API] Filtering by categoryId: {category_id}")
        except Exception as e:
            logger.error(f"[Products API] Invalid categoryId: {e}")
    
    pipeline = [
        # Stage 1: Filter active listings (and by category if specified)
        {"$match": base_match},
        # Stage 1b: Publication policy - the listing's seller must satisfy the
        # full public seller policy via publishable_seller_match() below (seller
        # role, Boolean gst.verified, gst.number + gst.status, status/accountStatus
        # active, isActive/canLogin true, not deleted, not banned/suspended).
        # Governance fields DO remove a listing: an inactive or suspended seller
        # is not publicly visible.
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller_doc"
        }},
        {"$unwind": "$seller_doc"},
        # Shared publication predicate: gst.verified is the literal Boolean true.
        {"$match": publishable_seller_match("seller_doc")},
        # Stage 2: Group by productId
        {"$group": {
            "_id": "$productId",
            "seller_ids": {"$addToSet": "$sellerId"},
            "allPrices": {"$push": "$pricingTiers"},
            "firstDescription": {"$first": "$description"},
            "firstImages": {"$first": "$images"},
            "firstProductName": {"$first": "$productName"},
            "firstCategoryId": {"$first": "$categoryId"},
            "firstCategoryName": {"$first": "$categoryName"}
        }},
        # Stage 3: Lookup product info
        {"$lookup": {
            "from": "products",
            "localField": "_id",
            "foreignField": "_id",
            "as": "product_info"
        }},
        {"$unwind": {
            "path": "$product_info",
            "preserveNullAndEmptyArrays": True
        }},
        # Stage 3b: Publication policy - the product record must exist. Product
        # lifecycle and SEO fields are not public visibility restrictions.
        # Single rule source: services/publication_eligibility.product_visibility_stage.
        product_visibility_stage("product_info"),
        # Stage 4: Lookup category from listing's categoryId
        {"$lookup": {
            "from": "categories",
            "localField": "firstCategoryId",
            "foreignField": "_id",
            "as": "category_info"
        }},
        {"$unwind": {
            "path": "$category_info",
            "preserveNullAndEmptyArrays": True
        }},
        # Stage 5: Project final shape
        {"$project": {
            "_id": {"$toString": "$_id"},
            "name": {"$ifNull": [
                {"$cond": [
                    {"$and": [
                        {"$eq": [{"$type": "$product_info.name"}, "string"]},
                        {"$gt": ["$product_info.name", ""]},
                    ]},
                    "$product_info.name",
                    None,
                ]},
                "$firstProductName",
            ]},
            "slug": "$product_info.slug",
            "description": {"$ifNull": ["$product_info.description", "$firstDescription"]},
            "categoryId": {"$toString": "$firstCategoryId"},
            "categoryName": {"$ifNull": ["$category_info.name", "$firstCategoryName"]},
            "images": {"$ifNull": ["$product_info.images", "$firstImages"]},
            "sellerCount": {"$size": "$seller_ids"},
            "minPrice": {
                "$min": {
                    "$reduce": {
                        "input": "$allPrices",
                        "initialValue": [],
                        "in": {
                            "$concatArrays": [
                                "$$value",
                                {"$map": {
                                    "input": {"$ifNull": ["$$this", []]},
                                    "as": "tier",
                                    "in": {"$ifNull": ["$$tier.pricePerUnit", "$$tier.price_per_unit"]}
                                }}
                            ]
                        }
                    }
                }
            }
        }},
        # Stage 6: Filter out products with neither a usable product name nor a
        # listing fallback. Both null and "" are rejected: the previous
        # {"$ne": None, "$ne": ""} literal was a duplicate dict key, so Python
        # silently kept only {"$ne": ""} and let null names through to the
        # response. $nin tests both values in one operator.
        {"$match": {"name": {"$nin": [None, ""]}}},
        # Stage 7: Sort and limit
        {"$sort": {"sellerCount": -1, "name": 1}},
        {"$limit": 500}
    ]
    
    try:
        products = await db.sellerListings.aggregate(pipeline).to_list(500)
        logger.info(f"[Products API] Found {len(products)} products")
        return products
    except Exception as e:
        logger.error(f"[Products API] Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============== SELLER PRODUCT CREATION (PROTECTED) ==============
# DEPRECATED: This endpoint allows sellers to create products directly.
# The correct architecture is:
# 1. Admin creates product TEMPLATE via POST /api/admin/products
# 2. Seller creates LISTING via POST /api/listings (with productId, images, pricingTiers)
# This endpoint is kept for backwards compatibility but should NOT be used for new features.

@api_router.post("/products")
async def create_product(
    product: SellerProductCreate,
    current_user: dict = Depends(require_verified_seller)
):
    """
    ⚠️ DEPRECATED: Use POST /api/listings instead.
    
    Create a new product (seller only).
    
    ARCHITECTURAL NOTE:
    - This endpoint is DEPRECATED. Products should be created by ADMIN only.
    - Sellers should create LISTINGS for existing products, not new products.
    - Use POST /api/listings with productId, images, and pricingTiers.
    
    SECURITY ENFORCEMENT:
    - Requires authenticated user with seller role
    - sellerId is ALWAYS taken from current_user (never from request body)
    - Request body with seller_id field will be REJECTED (extra="forbid")
    - Only users with isSeller=True can access this endpoint
    
    Returns:
        201: Product created successfully with product ID
        400: Validation error (invalid data)
        403: User is not a seller
        409: Duplicate product for this seller
    """
    from datetime import timezone
    from utils.identity import require_objectid
    
    # === IDENTITY GUARD: Validate category_id ===
    try:
        category_oid = require_objectid(product.category_id, "category_id")
    except HTTPException:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "INVALID_CATEGORY_ID",
                "message": "Invalid category_id format. Must be 24-character hex string."
            }
        )
    
    # === Verify category exists and is active ===
    # SSOT: Use isActive (camelCase)
    category = await db.categories.find_one({"_id": category_oid, "isActive": {"$ne": False}})
    if not category:
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "CATEGORY_NOT_FOUND",
                "message": f"Category {product.category_id} not found or is inactive."
            }
        )
    
    # === CRITICAL: Get sellerId from authenticated user ONLY ===
    # NEVER trust seller_id from request body
    seller_id = current_user.get("_id")
    if not seller_id:
        logger.error("[Products API] Authenticated user missing _id")
        raise HTTPException(status_code=500, detail="User identity error")
    
    seller_oid = ObjectId(seller_id) if isinstance(seller_id, str) else seller_id
    
    # === Check for duplicate product name for this seller ===
    # SSOT: Use isActive (camelCase)
    existing_product = await db.products.find_one({
        "name": {"$regex": f"^{re.escape(product.name)}$", "$options": "i"},
        "sellerId": seller_oid,
        "isActive": {"$ne": False}
    })
    
    if existing_product:
        raise HTTPException(
            status_code=409,
            detail={
                "error_code": "DUPLICATE_PRODUCT",
                "message": f"You already have a product named '{product.name}'."
            }
        )
    
    # === Generate SEO-optimized slug ===
    from services.seo_service import seo_service
    
    # Get category name for slug
    category_name_for_slug = None
    try:
        category_for_slug = await db.categories.find_one({"_id": category_oid})
        if category_for_slug:
            category_name_for_slug = category_for_slug.get("name")
    except:
        pass
    
    # Get existing slugs to ensure uniqueness
    existing_slugs = await db.products.distinct("slug")
    
    # Generate keyword-rich, SEO-friendly slug
    slug = seo_service.generate_seo_slug(product.name, category_name_for_slug, existing_slugs)
    
    # Pre-generate ALL SEO data for storage (SEO v5 enforcement)
    seo_title = seo_service.generate_seo_title(product.name, category_name_for_slug)
    seo_description = seo_service.generate_seo_description(product.name, category_name_for_slug, 0)
    seo_content = seo_service.generate_seo_content(
        product.name, category_name_for_slug, product.specifications or {}, product.description, 0, []
    )
    from services.seo_service import SEO_VERSION as _SEO_VERSION_CREATE
    
    # === Build product document with CANONICAL schema ===
    now = datetime.now(timezone.utc)
    
    product_doc = {
        "_id": ObjectId(),
        "name": product.name,
        "slug": slug,
        "family": product.family,
        "variant": product.variant,
        "description": product.description,
        "categoryId": category_oid,
        "sellerId": seller_oid,  # CANONICAL: From authenticated user ONLY
        "unit": product.unit,
        "price": product.price,
        "stock": product.stock,
        "moq": product.moq,
        "images": product.images[:10],  # Max 10 images
        "specifications": product.specifications,
        # SEO v5 fields - pre-generated for performance
        "seoTitle": seo_title,
        "seoDescription": seo_description,
        "seoContent": seo_content,
        "seoVersion": _SEO_VERSION_CREATE,
        "seoGeneratedAt": now.isoformat(),
        "legacyIds": [],  # For 301 redirect mapping
        "status": "active",
        "isActive": True,  # SSOT: camelCase
        "createdAt": now,
        "updatedAt": now,
        "createdBy": seller_oid,  # Audit trail
    }
    
    try:
        result = await db.products.insert_one(product_doc)
        product_id = str(result.inserted_id)
        # Queue SEO for the new product. Never fails the create.
        from services.seo_refresh_queue import enqueue_for_product as _enqueue_seo_product
        await _enqueue_seo_product(db, result.inserted_id, "product_created")
        
        logger.info(f"[Products API] Product created: id={product_id}, seller={seller_id}, name={product.name}")
        
        return {
            "success": True,
            "message": "Product created successfully",
            "product": {
                "_id": product_id,
                "name": product.name,
                "slug": slug,
                "categoryId": str(category_oid),
                "sellerId": str(seller_oid),
                "price": product.price,
                "status": "active",
                "createdAt": now.isoformat()
            }
        }
        
    except Exception as e:
        logger.error(f"[Products API] Failed to create product: {e}")
        raise HTTPException(
            status_code=500,
            detail={
                "error_code": "CREATE_FAILED",
                "message": "Failed to create product. Please try again."
            }
        )


@api_router.get("/products/by-category/{category_id}")
async def get_products_by_category(category_id: str):
    """Get all products in a category (for vendor listing)"""
    # Public product discovery: the product record's own lifecycle flags are not a
    # visibility restriction; seller GST + an active listing decide publication.
    # SSOT: Query both categoryId (ObjectId) and category_id (string) for backward compatibility
    try:
        cat_oid = ObjectId(category_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid category ID format")
    
    from services.publication_eligibility import public_product_query
    products = await db.products.find(await public_product_query(db, {
        "$or": [
            {"categoryId": cat_oid},
            {"category_id": category_id}
        ],
    })).sort("name", 1).to_list(500)  # Sort by name ascending
    # Same redaction as GET /products/{product_id}: this route returns whole documents.
    from services.seo_refresh_queue import strip_product_internal_fields
    
    # Normalize field name for frontend and filter by active status
    result = []
    for prod in products:
        serialized = serialize_mongo_doc(strip_product_internal_fields(prod))
        serialized['isActive'] = True  # Only active products reach here
        # Ensure categoryId is present and consistent
        if "categoryId" not in serialized and "category_id" in serialized:
            serialized["categoryId"] = serialized["category_id"]
        result.append(serialized)
    
    logger.info(f"[Products By Category] Found {len(result)} products for category {category_id}")
    return result


# ============== PUBLIC PRODUCT PAGE WITH SELLERS ==============

@api_router.get("/products/detail/{product_identifier}")
async def get_product_with_sellers(product_identifier: str):
    """
    Get product details with all active sellers.
    This is the main buyer product page endpoint.
    
    PRODUCT IDENTITY GOVERNANCE (TOKEN-BASED):
    1. Look up by product._id (ObjectId) - internal identity
    2. Look up by product.slug (exact match) - SEO-friendly URL identity
    3. Token-based fuzzy matching - handles partial slugs, word order variations
    
    Features:
    - Order-independent: "abc-xyz" matches "xyz-abc-supplier-india"
    - Partial slugs: "abc" matches "abc-tools-supplier-india"
    - City tolerance: "abc-mumbai" still finds "abc-supplier-india"
    
    All seller lookups use productId (ObjectId) only.
    """
    from urllib.parse import unquote
    from bson import ObjectId
    from services.slug_resolver_service import create_slug_resolver
    
    decoded_identifier = unquote(product_identifier)
    product_info = None
    needs_redirect = False
    canonical_slug = None
    
    # ==================== TOKEN-BASED IDENTITY RESOLUTION ====================
    # Use the enterprise slug resolver for flexible matching
    
    slug_resolver = create_slug_resolver(db)
    product_info, needs_redirect, canonical_slug, _ = await slug_resolver.resolve_slug(decoded_identifier)
    
    if not product_info:
        logger.warning(f"[ProductDetail] Product not found: {decoded_identifier}")
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Fetch full product document if we only have partial data
    if "_id" in product_info and "categoryId" not in product_info:
        full_product = await db.products.find_one({"_id": product_info["_id"]})
        if full_product:
            product_info = full_product
    
    # Publication policy (services/publication_eligibility): the product record must
    # exist and at least one GST-verified seller must publish it. Not public -> same
    # 404 as not found (no existence leak).
    from services.publication_eligibility import product_is_publicly_visible, publicly_listed_product_ids
    if not product_is_publicly_visible(product_info):
        logger.warning(f"[ProductDetail] Product not publicly visible: {decoded_identifier}")
        raise HTTPException(status_code=404, detail="Product not found")
    # Eligible active seller listing is mandatory (same rule as GET /products/{id}).
    if product_info["_id"] not in await publicly_listed_product_ids(db, [product_info["_id"]]):
        logger.warning(f"[ProductDetail] No eligible seller listing: {decoded_identifier}")
        raise HTTPException(status_code=404, detail="Product not found")
    logger.info(f"[ProductDetail] Found product: {product_info.get('name')} (slug: {canonical_slug})")
    
    # ==================== SELLER LISTINGS LOOKUP ====================
    # CANONICAL: Use productId (ObjectId) for joins - NO legacy fallbacks
    product_oid = product_info["_id"]
    
    listings = await db.sellerListings.find({
        "productId": product_oid,
        "status": "active",
        "isActive": True  # SSOT: camelCase
    }).to_list(100)
    
    logger.info(f"[ProductDetail] Found {len(listings)} active listings for product {product_oid}")
    
    if not listings:
        raise HTTPException(status_code=404, detail="Product has no active sellers")
    
    # ==================== BUILD SELLERS LIST ====================
    sellers = []
    for listing in listings:
        # Get seller info - CANONICAL: Use sellerId (ObjectId)
        seller_info = None
        seller_id = listing.get("sellerId")  # CANONICAL: No fallback to seller_id
        if not isinstance(seller_id, ObjectId):
            logger.warning(f"[ProductDetail] Invalid sellerId type in listing {listing['_id']}")
            continue
        
        seller_id_str = str(seller_id)
        
        try:
            seller = await db.users.find_one({"_id": seller_id})
            # Publication policy: a listing is shown publicly only when its seller
            # satisfies the full nine-condition public rule (see
            # services/publication_eligibility.seller_visibility_gates), even if the
            # listing says active.
            from services.publication_eligibility import seller_is_publicly_visible
            if not seller_is_publicly_visible(seller):
                continue
            if seller:
                seller_info = {
                    "businessName": seller.get("businessName", "Seller"),
                    "city": seller.get("city"),
                    "state": seller.get("state"),
                    "badgeType": seller.get("badgeType", "none")
                }
        except Exception:
            pass
        
        # Extract pricing tiers and transform to frontend expected format
        raw_pricing = listing.get("pricingTiers", [])
        serialized_pricing = []
        for tier in (raw_pricing or []):
            if isinstance(tier, dict):
                # Transform camelCase to snake_case for frontend compatibility
                serialized_pricing.append({
                    "quantityMin": tier.get("minQty") or tier.get("quantityMin") or tier.get("min_quantity", 1),
                    "quantityMax": tier.get("maxQty") or tier.get("quantityMax") or tier.get("max_quantity"),
                    "pricePerUnit": tier.get("pricePerUnit") or tier.get("pricePerUnit") or 0,
                })
            else:
                serialized_pricing.append(tier)
        
        # Serialize specifications
        specs = listing.get("specifications", {})
        if isinstance(specs, dict):
            specs = serialize_mongo_doc(specs)
        
        sellers.append({
            "listingId": str(listing["_id"]),
            "sellerId": seller_id_str,
            "companyName": seller_info.get("businessName", "Seller") if seller_info else "Seller",
            "location": f"{seller_info.get('city', '')}, {seller_info.get('state', '')}" if seller_info else "India",
            "badgeType": seller_info.get("badgeType", "none") if seller_info else "none",
            "moq": listing.get("moq", 1),
            "pricingTiers": serialized_pricing,
            "leadTimeDays": listing.get("leadTime"),
            "stockStatus": listing.get("stockStatus", "in_stock"),
            "images": listing.get("images", [])[:2],
            "specifications": specs
        })
    
    # ==================== BUILD RESPONSE ====================
    # Get category name from categories collection
    category_id = product_info.get("categoryId")
    category_id_str = str(category_id) if isinstance(category_id, ObjectId) else category_id
    category_name = None
    
    if category_id:
        try:
            cat_oid = ObjectId(category_id) if isinstance(category_id, str) else category_id
            category_doc = await db.categories.find_one({"_id": cat_oid})
            if category_doc:
                category_name = category_doc.get("name")
        except Exception as e:
            logger.warning(f"Failed to fetch category name: {e}")
    
    # Serialize spec_schema
    spec_schema = []
    if product_info.get("specSchema"):
        for spec in product_info["specSchema"]:
            spec_schema.append(serialize_mongo_doc(spec) if isinstance(spec, dict) else spec)
    
    # Get images from product (canonical source)
    images = product_info.get("images", [])
    safe_images = []
    for img in (images or []):
        if isinstance(img, ObjectId):
            safe_images.append(str(img))
        elif isinstance(img, dict):
            safe_images.append(serialize_mongo_doc(img))
        else:
            safe_images.append(img)
    
    # Publication policy: a product with no publishable seller listing is not public.
    # Same 404 as not found (no existence leak).
    if not sellers:
        raise HTTPException(status_code=404, detail="Product has no active sellers")

    # F1: sellerCount is the DISTINCT ELIGIBLE seller count (authoritative,
    # approved Phase 1 rules) — never the number of listing cards.
    from services.seller_stats_service import fetch_product_seller_stats
    seller_stats = await fetch_product_seller_stats(db, product_oid)

    response_data = {
        "productId": str(product_info["_id"]),
        "productName": product_info.get("name"),
        "slug": product_info.get("slug"),
        "categoryId": category_id_str,
        "categoryName": category_name,
        "description": product_info.get("description"),
        "specifications": serialize_mongo_doc(product_info.get("normalizedSpecs", {})),
        "images": safe_images,
        "specSchema": spec_schema,
        "normalized_spec_hash": product_info.get("normalized_spec_hash"),
        "sellerCount": seller_stats["sellerCount"],
        "listingCount": seller_stats["listingCount"],
        "verifiedSellerCount": seller_stats["verifiedSellerCount"],
        "sellers": sellers
    }
    
    # Add redirect info for frontend to handle canonical URLs
    if needs_redirect and canonical_slug:
        response_data["redirect"] = {
            "needed": True,
            "canonicalSlug": canonical_slug,
            "canonicalUrl": f"https://udyogconnect.in/products/{canonical_slug}"
        }
    
    return response_data


# ============== SEO DATA ENDPOINT ==============

@api_router.get("/products/{product_identifier}/seo")
async def get_product_seo_data(product_identifier: str):
    """
    Get SEO data for a product page (MARKETPLACE STANDARD v2.0).
    
    Returns:
    - seoTitle (55-65 chars, CTR-optimized)
    - seoDescription (150-160 chars, with seller count, price, MOQ)
    - seoContent (H1/H2 structured; word count bounded by
      SEOService.SEO_CONTENT_WORD_MIN..SEO_CONTENT_WORD_MAX, never by a number
      restated here)
    - jsonLd (Product + AggregateOffer schema)
    - breadcrumbJsonLd
    - faqJsonLd (FAQ schema for rich snippets)
    - internalLinks (category, similar products, city pages)
    - sellersByCity (for city grouping UI)
    
    PUBLIC endpoint - no auth required.
    """
    from urllib.parse import unquote
    from services.seo_service import seo_service, SEO_VERSION
    from services.slug_resolver_service import create_slug_resolver
    from services.seller_stats_service import fetch_product_seller_stats
    
    decoded_identifier = unquote(product_identifier)
    
    # Use token-based resolver for flexible slug matching
    slug_resolver = create_slug_resolver(db)
    product_info, needs_redirect, canonical_slug, _ = await slug_resolver.resolve_slug(decoded_identifier)
    
    if not product_info:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Fetch full product document if needed
    if "_id" in product_info and "categoryId" not in product_info:
        full_product = await db.products.find_one({"_id": product_info["_id"]})
        if full_product:
            product_info = full_product
    
    product_oid = product_info["_id"]
    product_name = product_info.get("name", "")
    # Publication policy: SEO payload is public only for an approved, visible product.
    from services.publication_eligibility import product_is_publicly_visible as _pub_visible
    from services.publication_eligibility import publicly_listed_product_ids as _listed_ids
    from services.publication_eligibility import publishable_seller_match as _publishable_seller_match
    if not _pub_visible(product_info):
        raise HTTPException(status_code=404, detail="Product not found")
    # A publishable listing is mandatory: an approved product with no eligible seller
    # must not expose SEO metadata (robots index, JSON-LD). Same 404 as the detail route.
    if product_oid not in await _listed_ids(db, [product_oid]):
        raise HTTPException(status_code=404, detail="Product not found")
    product_slug = product_info.get("slug", "")
    
    # Get category info
    category_name = None
    category_slug = None
    category_id = product_info.get("categoryId")
    category_doc = None
    if category_id:
        try:
            cat_oid = ObjectId(category_id) if isinstance(category_id, str) else category_id
            category_doc = await db.categories.find_one({"_id": cat_oid})
            if category_doc:
                category_name = category_doc.get("name")
                category_slug = category_doc.get("slug")
                # P1 (2026-12-19): a deployment can store categories without a
                # persisted slug. Fall back to the same deterministic slug the
                # category route and the sitemap use, so this page never links
                # to /categories/<ObjectId> (a 308 stub, not a page). Read-only:
                # no document is written.
                if not category_slug:
                    from services.category_slug_service import slugify_category_name
                    category_slug = slugify_category_name(category_name or "")
        except:
            pass
    
    # F1: authoritative seller stats — one $facet aggregation per product
    # (no per-seller queries). sellerCount = DISTINCT ELIGIBLE sellers under
    # the approved Phase 1 rules; listingCount = total active listings;
    # verifiedSellerCount = eligible sellers with users.gst.verified.
    seller_stats = await fetch_product_seller_stats(db, product_oid)

    # Get publicly visible seller listings with seller info. Public visibility
    # policy: the listing has status == "active" and isActive is True (above) and
    # the seller satisfies all NINE public conditions enforced by
    # ``publishable_seller_match`` below - seller role, Boolean gst.verified,
    # gst.number and gst.status, status/accountStatus active, isActive true, not
    # deleted, not banned/suspended. ``sellerStatus`` approval, ``canLogin``,
    # profile completeness and email verification are NOT visibility filters
    # (they gate publishing new listings, not being seen). So every card and
    # every derived price/MOQ/city stat comes from a publicly visible listing
    # and can never contradict sellerCount.
    pipeline = [
        {"$match": {"productId": product_oid, "status": "active", "isActive": True}},
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "sellerData"
        }},
        {"$unwind": "$sellerData"},
        {"$match": {
            # Central public visibility policy: the full nine-condition seller
            # rule (services/publication_eligibility.seller_visibility_gates).
            # ``sellerStatus`` approval is authorization to publish, not a
            # visibility condition, so it is deliberately absent here.
            **_publishable_seller_match("sellerData"),
        }},
        {"$project": {
            "_id": 1,
            "sellerId": 1,
            "pricingTiers": 1,
            "moq": 1,
            "images": {"$slice": ["$images", 2]},
            "searchableAttributes": 1,
            "specifications": 1,
            # No placeholder: a missing business name stays null, so the seller
            # name is omitted from JSON-LD rather than invented.
            "companyName": {"$ifNull": ["$sellerData.profile.businessName", None]},
            "city": "$sellerData.profile.city",
            "state": "$sellerData.profile.state",
            "badgeType": {"$ifNull": ["$sellerData.badgeType", "none"]},
            # JSON-LD availability inputs (read-only). Absent stock stays absent
            # so it is reported as unknown, never as in stock.
            "status": 1,
            "stock": 1,
            "currency": 1,
            "sellerVerified": {"$eq": ["$sellerData.gst.verified", True]},
        }}
    ]
    
    listings = await db.sellerListings.aggregate(pipeline).to_list(100)
    
    # Build sellers list and collect statistics
    sellers_for_jsonld = []
    all_prices = []
    all_moqs = []
    all_cities = set()
    
    for listing in listings:
        lowest_price = None
        pricing_tiers = listing.get("pricingTiers", [])
        if pricing_tiers:
            prices = [t.get("pricePerUnit") or t.get("price", 0) for t in pricing_tiers if t]
            if prices:
                lowest_price = min(prices)
                all_prices.extend(prices)
        
        moq = listing.get("moq")
        if moq:
            all_moqs.append(moq)
        
        city = listing.get("city")
        if city:
            all_cities.add(city)
        
        sellers_for_jsonld.append({
            "sellerId": str(listing.get("sellerId")),
            "companyName": listing.get("companyName") or None,
            "city": city,
            "state": listing.get("state"),
            "pricingTiers": listing.get("pricingTiers", []),
            "lowestPrice": lowest_price,
            "moq": moq,
            "images": listing.get("images", []),
            "badgeType": listing.get("badgeType", "none"),
            "status": listing.get("status"),
            "stock": listing.get("stock"),
            "currency": listing.get("currency"),
            "sellerVerified": bool(listing.get("sellerVerified")),
            "specifications": listing.get("specifications") or listing.get("searchableAttributes", {})
        })
    
    # Calculate price/MOQ stats for SEO description
    min_price = min(all_prices) if all_prices else None
    max_price = max(all_prices) if all_prices else None
    min_moq = min(all_moqs) if all_moqs else None
    available_cities = list(all_cities)
    # F1: the authoritative supplier count is the distinct eligible seller
    # count — never the number of listing cards.
    seller_count = seller_stats["sellerCount"]
    
    # Group sellers by city for UI
    sellers_by_city = {}
    for seller in sellers_for_jsonld:
        city = seller.get("city") or "Other"
        if city not in sellers_by_city:
            sellers_by_city[city] = []
        sellers_by_city[city].append({
            "companyName": seller.get("companyName"),
            "state": seller.get("state"),
            "lowestPrice": seller.get("lowestPrice"),
            "badgeType": seller.get("badgeType")
        })
    
    # Sort cities by seller count (descending)
    sellers_by_city = dict(sorted(
        sellers_by_city.items(),
        key=lambda x: len(x[1]),
        reverse=True
    ))
    
    # Get specifications for SEO content
    specifications = product_info.get("normalizedSpecs") or product_info.get("specifications") or {}
    if not specifications and sellers_for_jsonld:
        specifications = sellers_for_jsonld[0].get("specifications", {})
    
    # Get similar products for internal linking
    similar_products = []
    if category_id:
        try:
            cat_oid = ObjectId(category_id) if isinstance(category_id, str) else category_id
            from services.publication_eligibility import public_product_query
            similar = await db.products.find(await public_product_query(db, {
                "categoryId": cat_oid,
                "_id": {"$ne": product_oid},
            })).limit(5).to_list(5)
            similar_products = [{"_id": str(p["_id"]), "name": p.get("name"), "slug": p.get("slug")} for p in similar]
        except:
            pass
    
    # Generate SEO data using MARKETPLACE STANDARD v2.0
    # Use stored SEO data if available, otherwise generate fresh. A stored title
    # is served only when it satisfies the title contract (length + brand +
    # "India"); otherwise the builder regenerates it, so a stored title can no
    # longer bypass the brand suffix.
    seo_title = seo_service.resolve_seo_title(
        product_info.get("seoTitle"), product_name, category_name
    )
    # B5: a stored description is served only when it is usable (not broken, not
    # a name repeat) AND it is either manually edited or written by the current
    # SEO version. Otherwise a distinct per-product description is generated.
    stored_description = seo_service.usable_stored_description(product_info, product_name)
    stored_is_current = stored_description and (
        product_info.get("seoManuallyEdited")
        or (product_info.get("seoVersion") or 0) >= SEO_VERSION
    )
    if stored_is_current:
        seo_description = stored_description
    else:
        seo_description = seo_service.generate_product_description(
            product_name, product_slug, seller_count, min_price, max_price,
            category_name=category_name,
        )
    # The same contract governs stored and generated content: a stored block that
    # falls outside the word/H1/H2 contract is replaced by a generated one, so
    # one rule decides what is served. Generation runs only when it is needed.
    stored_content = product_info.get("seoContent")
    if stored_content and seo_service.validate_seo_content(stored_content)["ok"]:
        seo_content = stored_content
    else:
        seo_content = seo_service.generate_seo_content(
            product_name, category_name, specifications,
            product_info.get("description"), seller_count, available_cities
        )
    
    # Generate JSON-LD structured data
    product_json_ld = seo_service.generate_json_ld(
        product_info,
        sellers_for_jsonld,
        category_name,
        seller_count=seller_count,
        description=seo_description,
    )
    
    breadcrumb_json_ld = seo_service.generate_breadcrumb_json_ld(
        product_name,
        product_slug,
        category_name,
        category_slug
    )
    
    # Generate FAQ JSON-LD for rich snippets
    faq_json_ld = seo_service.generate_faq_json_ld(
        product_name, category_name, seller_count, min_price
    )
    
    # Per-city intent verdicts, from the canonical eligibility rule. Intent+city
    # links are emitted only where the intent's own requirement holds, so the page
    # cannot advertise a URL its own endpoint answers with 404.
    city_intent_map: dict = {}
    if available_cities:
        try:
            from services.city_eligibility_service import eligible_cities_for_product
            from services.seo_service import SUPPORTED_INTENTS as _INTENTS
            city_intent_map = {
                row["city"]: row["intents"]
                for row in await eligible_cities_for_product(
                    db, product_oid, intents=list(_INTENTS)
                )
            }
        except Exception:
            # Never break the product page for an internal-link detail. An EMPTY
            # map is deliberate here and is NOT the same as None: it means
            # "verdicts were required but none could be computed", so the helper
            # emits no intent link at all rather than an unverified one. City
            # links are unaffected -- they come from ``available_cities``.
            logger.warning("intent eligibility unavailable for %s", product_slug, exc_info=True)
            city_intent_map = {}

    # Generate internal links (with programmatic intent+city pages)
    internal_links = seo_service.generate_internal_links(
        str(product_oid),
        product_name,
        str(category_id) if category_id else None,
        category_name,
        category_slug,
        similar_products,
        available_cities,
        product_slug=product_slug,
        city_intent_eligibility=city_intent_map,
    )
    
    seo_response = {
        "productId": str(product_oid),
        "productName": product_name,
        "slug": product_slug,
        "categoryName": category_name,
        "categorySlug": category_slug,
        "categoryId": str(category_id) if category_id else None,
        "seoTitle": seo_title,
        "seoDescription": seo_description,
        "seoContent": seo_content,
        "jsonLd": product_json_ld,
        "breadcrumbJsonLd": breadcrumb_json_ld,
        "faqJsonLd": faq_json_ld,
        "internalLinks": internal_links,
        "sellerCount": seller_count,
        "listingCount": seller_stats["listingCount"],
        "verifiedSellerCount": seller_stats["verifiedSellerCount"],
        "sellersByCity": sellers_by_city,
        "minPrice": min_price,
        "maxPrice": max_price,
        "minMoq": min_moq,
        "availableCities": available_cities,
        "canonicalUrl": f"https://udyogconnect.in/products/{product_slug}"
    }
    
    # Add redirect info for frontend canonical URL handling
    if needs_redirect and canonical_slug:
        seo_response["redirect"] = {
            "needed": True,
            "canonicalSlug": canonical_slug,
            "canonicalUrl": f"https://udyogconnect.in/products/{canonical_slug}"
        }
    
    return seo_response


# ============== PRODUCT CATALOG - HIERARCHY & SEARCH ==============
# NOTE: These routes MUST come BEFORE /products/{product_id} to avoid route conflicts

@api_router.get("/products/search")
async def search_products_by_name(q: str, limit: int = 10):
    """Search products by name and return with slugs for navigation"""
    if not q or len(q) < 2:
        return []
    
    from services.publication_eligibility import public_product_query
    query = await public_product_query(db, {
        "$or": [
            {"name": {"$regex": q, "$options": "i"}},
            {"family": {"$regex": q, "$options": "i"}},
            {"variant": {"$regex": q, "$options": "i"}}
        ]
    })
    
    products = await db.products.find(query).limit(limit).to_list(limit)
    
    results = []
    for p in products:
        results.append({
            "_id": str(p["_id"]),
            "name": p.get("name", ""),
            "slug": p.get("slug", ""),
            "family": p.get("family"),
            "variant": p.get("variant")
        })
    
    return results

@api_router.get("/products/search/typeahead")
async def product_typeahead(q: str, category_id: Optional[str] = None, limit: int = 20):
    """Type-ahead product search for vendor listing creation"""
    if not q or len(q) < 2:
        return []
    
    from services.publication_eligibility import public_product_query
    match_filter = {"active": True}
    if category_id:
        match_filter["categoryId"] = ObjectId(category_id)
    
    # Search in name, family, variant
    match_filter["$or"] = [
        {"name": {"$regex": q, "$options": "i"}},
        {"family": {"$regex": q, "$options": "i"}},
        {"variant": {"$regex": q, "$options": "i"}}
    ]
    
    pipeline = [
        {"$match": await public_product_query(db, match_filter)},
        {"$lookup": {
            "from": "categories",
            "localField": "categoryId",
            "foreignField": "_id",
            "as": "category"
        }},
        {"$unwind": {"path": "$category", "preserveNullAndEmptyArrays": True}},
        {"$project": {
            "_id": 1,
            "name": 1,
            "family": 1,
            "variant": 1,
            "unit": 1,
            "categoryId": 1,
            "categoryName": "$category.name",
            "specSchema": 1,
            "description": 1
        }},
        {"$limit": limit}
    ]
    
    products = await db.products.aggregate(pipeline).to_list(limit)
    return serialize_doc(products)

@api_router.get("/products/hierarchy")
async def get_product_hierarchy(category_id: Optional[str] = None):
    """Get product hierarchy: Category → Family → Variant for dropdown selection"""
    from services.publication_eligibility import public_product_query
    match_filter = {"active": True}
    if category_id:
        match_filter["categoryId"] = ObjectId(category_id)
    
    pipeline = [
        {"$match": await public_product_query(db, match_filter)},
        {"$lookup": {
            "from": "categories",
            "localField": "categoryId",
            "foreignField": "_id",
            "as": "category"
        }},
        {"$unwind": {"path": "$category", "preserveNullAndEmptyArrays": True}},
        {"$group": {
            "_id": {
                "categoryId": "$categoryId",
                "categoryName": "$category.name",
                "family": "$family"
            },
            "variants": {
                "$push": {
                    "productId": "$_id",
                    "variant": "$variant",
                    "name": "$name",
                    "unit": "$unit",
                    "specSchema": "$spec_schema"
                }
            }
        }},
        {"$group": {
            "_id": {
                "categoryId": "$_id.categoryId",
                "categoryName": "$_id.category_name"
            },
            "families": {
                "$push": {
                    "family": "$_id.family",
                    "variants": "$variants"
                }
            }
        }},
        {"$project": {
            "_id": 0,
            "categoryId": "$_id.categoryId",
            "categoryName": "$_id.category_name",
            "families": 1
        }},
        {"$sort": {"categoryName": 1}}
    ]
    
    hierarchy = await db.products.aggregate(pipeline).to_list(100)
    return serialize_doc(hierarchy)

@api_router.get("/products/families/{category_id}")
async def get_product_families(category_id: str):
    """Get unique product families within a category"""
    from services.publication_eligibility import public_product_query
    pipeline = [
        {"$match": await public_product_query(db, {"categoryId": ObjectId(category_id), "active": True})},
        {"$group": {"_id": "$family"}},
        {"$project": {"_id": 0, "family": "$_id"}},
        {"$sort": {"family": 1}}
    ]
    families = await db.products.aggregate(pipeline).to_list(100)
    return [f["family"] for f in families if f.get("family")]

@api_router.get("/products/variants/{category_id}/{family}")
async def get_product_variants(category_id: str, family: str):
    """Get product variants within a family"""
    from services.publication_eligibility import public_product_query
    products = await db.products.find(await public_product_query(db, {
        "categoryId": ObjectId(category_id),
        "family": family,
        "active": True
    })).to_list(100)
    # Whole documents; remove the claim bookkeeping fields (see GET /products/{id}).
    from services.seo_refresh_queue import strip_product_internal_fields
    return serialize_doc([strip_product_internal_fields(p) for p in products])

# This route MUST come AFTER all specific /products/* routes to avoid conflicts
@api_router.get("/products/{product_id}")
async def get_product(product_id: str):
    try:
        obj_id = ObjectId(product_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID")

    from services.publication_eligibility import product_is_publicly_visible, publicly_listed_product_ids
    product = await db.products.find_one({"_id": obj_id})

    # Publication policy: same 404 for not found and not publicly visible.
    # Product-level SEO/visibility AND at least one eligible active seller listing.
    if not product or not product_is_publicly_visible(product):
        raise HTTPException(status_code=404, detail="Product not found")
    if obj_id not in await publicly_listed_product_ids(db, [obj_id]):
        raise HTTPException(status_code=404, detail="Product not found")

    # The whole document is returned, so the claim bookkeeping fields
    # (seoOwnerToken / seoOwnerDeadline / seoClaimSeq) are removed first: they
    # identify a live worker claim and are never public payload.
    from services.seo_refresh_queue import strip_product_internal_fields
    return serialize_mongo_doc(strip_product_internal_fields(product))


# ============== PRODUCT REQUEST ENDPOINTS ==============

@api_router.post("/product-requests")
async def create_product_request(request: ProductRequestCreate, scope=Depends(require_seller_scope("manage_listings"))):
    """Vendor submits a request for a product not found in catalog"""
    user = scope.user
    # Check if similar request already exists
    existing = await db.product_requests.find_one({
        "categoryId": ObjectId(request.categoryId),
        "productName": {"$regex": f"^{request.productName}$", "$options": "i"},
        "status": {"$in": ["pending", "approved"]}
    })
    
    if existing:
        if existing.get("status") == "approved":
            return {"message": "This product already exists", "productId": str(existing.get("approved_product_id"))}
        return {"message": "A similar request is already pending review", "request_id": str(existing["_id"])}
    
    request_doc = {
        "_id": ObjectId(),
        "categoryId": ObjectId(request.categoryId),
        "family": request.family,
        "variant": request.variant,
        "productName": request.productName,
        "technicalDetails": request.technicalDetails,
        "supportingDocument": request.supportingDocument,
        "requestedBy": ObjectId(scope.seller_id),
        "requestedByActor": ObjectId(scope.actor_id) if scope.actor_id else None,
        "status": "pending",  # pending, approved, rejected
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc)
    }
    
    await db.product_requests.insert_one(request_doc)
    return {
        "message": "Product request submitted for admin review",
        "request_id": str(request_doc["_id"]),
        "status": "pending"
    }

@api_router.get("/product-requests/my")
async def get_my_product_requests(scope=Depends(require_seller_scope("manage_listings"))):
    """Get current user's product requests"""
    requests = await db.product_requests.find({
        "requestedBy": ObjectId(scope.seller_id)
    }).sort("createdAt", -1).to_list(50)
    return serialize_doc(requests)

@api_router.post("/admin/product-requests/{request_id}/approve")
async def approve_product_request(request_id: str, admin: dict = Depends(require_admin)):
    """Admin approves a product request and creates the product"""
    try:
        request = await db.product_requests.find_one({"_id": ObjectId(request_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request ID format")
    
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")
    
    if request.get("status") != "pending":
        raise HTTPException(status_code=400, detail="Request already processed")
    
    # Create the product
    prod_doc = {
        "_id": ObjectId(),
        "categoryId": request["categoryId"],
        "family": request.get("family", ""),
        "variant": request.get("variant", ""),
        "name": request["productName"],
        "description": request.get("technicalDetails", ""),
        "unit": "pieces",
        "standardParameters": [],
        "specSchema": [],
        "isActive": True,  # SSOT: camelCase
        "createdAt": datetime.now(timezone.utc),
        "createdBy": str(admin["_id"]),
        "created_from_request": ObjectId(request_id)
    }
    await db.products.insert_one(prod_doc)
    # Queue SEO for the approved product. Never fails the approval.
    from services.seo_refresh_queue import enqueue_for_product as _enqueue_seo_product
    await _enqueue_seo_product(db, prod_doc["_id"], "product_request_approved")
    
    # Update request status
    await db.product_requests.update_one(
        {"_id": ObjectId(request_id)},
        {"$set": {
            "status": "approved",
            "approved_product_id": prod_doc["_id"],
            "approvedBy": str(admin["_id"]),
            "updatedAt": datetime.now(timezone.utc)
        }}
    )
    
    logger.info(f"Admin {admin['email']} approved product request: {request_id}")
    return {"message": "Product created", "productId": str(prod_doc["_id"])}

@api_router.post("/admin/product-requests/{request_id}/reject")
async def reject_product_request(
    request_id: str, 
    reason: str = "Does not meet catalog criteria",
    admin: dict = Depends(require_admin)
):
    """Admin rejects a product request"""
    try:
        request = await db.product_requests.find_one({"_id": ObjectId(request_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid request ID format")
    
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")
    
    await db.product_requests.update_one(
        {"_id": ObjectId(request_id)},
        {"$set": {
            "status": "rejected",
            "rejectionReason": reason,
            "rejectedBy": str(admin["_id"]),
            "updatedAt": datetime.now(timezone.utc)
        }}
    )
    
    logger.info(f"Admin {admin['email']} rejected product request: {request_id}")
    return {"message": "Request rejected"}

# ============== LISTING ENDPOINTS ==============

async def _claim_legacy_listing_without_variant(db, product_oid, seller_oid, variant_oid):
    """
    Return the seller's legacy listing for (product, seller) that has no
    `variantId`, but only when adopting it is unambiguous.

    A listing written before variant-aware identity can carry `variantId: None`.
    Such a row cannot be matched to a variant by itself, so it is adopted only
    when there is exactly one candidate AND the product has exactly one variant
    (the only variant the row can possibly mean). In every other case the row is
    left untouched and the caller creates a variant-specific listing: a missing
    variant is never attached to an arbitrary listing, and no legacy row is
    deduplicated or deleted.
    """
    legacy = await db.sellerListings.find({
        "productId": product_oid,
        "sellerId": seller_oid,
        "variantId": None,  # matches both an explicit null and a missing field
    }).to_list(length=2)

    if not legacy:
        return None

    if len(legacy) > 1:
        logger.warning(
            "Legacy listings without variantId are ambiguous for product %s "
            "seller %s (%d rows); none is adopted",
            product_oid, seller_oid, len(legacy),
        )
        return None

    variant_count = await db.productVariants.count_documents({"productId": product_oid})
    if variant_count != 1:
        logger.warning(
            "Legacy listing %s for product %s has no variantId and the product "
            "has %s variants; leaving it untouched",
            legacy[0].get("_id"), product_oid, variant_count,
        )
        return None

    # Conditional claim: if a concurrent request claims the row first, this
    # matches nothing and the caller falls through to creating a new listing.
    try:
        claimed = await db.sellerListings.update_one(
            {"_id": legacy[0]["_id"], "variantId": None},
            {"$set": {
                "variantId": variant_oid,
                "updatedAt": datetime.now(timezone.utc),
            }},
        )
    except DuplicateKeyError:
        logger.warning(
            "Legacy listing %s could not claim variant %s (duplicate key); "
            "leaving it untouched",
            legacy[0].get("_id"), variant_oid,
        )
        return None

    if claimed.modified_count != 1:
        return None
    return await db.sellerListings.find_one({"_id": legacy[0]["_id"]})


@api_router.post("/listings")
async def create_listing(listing: ListingCreate, scope=Depends(require_seller_scope("manage_listings"))):
    """
    Create or update a seller listing.
    
    SSOT: Uses seller_listings collection exclusively.
    Unique constraint: (sellerId, productId, variantId) - ONE listing per
    product variant per seller. A seller may hold several listings for the same
    product, one per variant.
    
    Behavior:
    - If a listing exists for this (seller, product, variant) -> UPDATE it
    - If no listing exists -> CREATE a new one
    - Legacy rows without `variantId` are adopted only when unambiguous
    - This prevents 409 conflicts and provides better UX
    """
    # Verify product exists
    product = await db.products.find_one({"_id": ObjectId(listing.productId)})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    user = scope.user
    seller_oid = ObjectId(scope.seller_id)
    product_oid = ObjectId(listing.productId)

    # Resolve the variant BEFORE selecting the listing row. One seller can hold
    # several listings for the same product (one per variant), so a lookup on
    # (productId, sellerId) alone can select - and then overwrite - a different
    # variant of the same product.
    #
    # The variant is resolved through the shared variant service (same path as
    # POST /api/seller/listings). Never fabricate a variant or template ID.
    from services.product_variant_service import ProductVariantService
    if not product.get("isActive", True):
        raise HTTPException(status_code=400, detail="Product is not active")
    if not product.get("specTemplateIds"):
        raise HTTPException(status_code=400, detail="Product has no specTemplateIds")
    try:
        variant = await ProductVariantService(db).get_or_create_variant(
            product_id=listing.productId,
            attributes=listing.attributes or {}
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    variant_oid = ObjectId(variant["_id"])

    # Listing identity is seller + product + variant, matching the unique index
    # sellerId_1_productId_1_variantId_1. Ownership is unchanged: seller_oid
    # still comes from the resolved seller scope, never from the request body.
    existing = await db.sellerListings.find_one({
        "productId": product_oid,
        "sellerId": seller_oid,
        "variantId": variant_oid,
    })
    if existing is None:
        existing = await _claim_legacy_listing_without_variant(
            db, product_oid, seller_oid, variant_oid
        )
    # Draft creation never activates a listing. Publication is decided only by
    # publish_listing(), which applies the centralized eligibility policy and
    # the shared completeness rules. A direct isDraft=False request is recorded
    # as an inactive draft; the caller must then call the explicit publish endpoint.
    
    
    # Convert pricingSlabs to pricingTiers format (SSOT schema)
    pricing_tiers = []
    for slab in listing.pricingSlabs:
        pricing_tiers.append({
            "minQty": slab.minQuantity,
            "maxQty": slab.maxQuantity,
            "pricePerUnit": slab.pricePerUnit
        })
    
    now = datetime.now(timezone.utc)
    
    # Get categoryId from product (canonical reference)
    category_oid = product.get("categoryId")
    if isinstance(category_oid, str):
        category_oid = ObjectId(category_oid)
    
    if existing:
        # UPDATE existing listing instead of returning 409
        update_data = {
            "variantId": variant_oid,
            "searchableAttributes": variant.get("attributes", {}),
            # Status is deliberately NOT written on update: a legacy re-save must
            # neither publish nor unpublish. Activation is publish_listing() only.
            "stock": listing.quantity,
            "moq": listing.moq,
            "maxCapacity": listing.maxCapacity,
            "capacityTimeBasis": listing.capacityTimeBasis,
            "leadTime": listing.leadTime or "7 days",
            "pricingTiers": pricing_tiers,
            "sellerRole": listing.sellerRole,
            "specifications": listing.specifications,
            "description": listing.description,
            "images": listing.images,
            "packagingSize": listing.packagingSize,
            "deliveryLocations": listing.deliveryLocations,
            "sellerNotes": listing.sellerNotes,
            "updatedAt": now,
        }
        if listing.purchase_price is not None:
            update_data["purchase_price"] = listing.purchase_price
        if listing.selling_price is not None:
            update_data["selling_price"] = listing.selling_price
        
        update_result = await db.sellerListings.update_one(
            {"_id": existing["_id"]},
            {"$set": update_data}
        )
        if update_result.matched_count > 0:
            from services.seo_refresh_queue import enqueue_for_product
            await enqueue_for_product(db, product_oid, "listing_updated")
        
        # Fetch and return updated document
        updated = await db.sellerListings.find_one({"_id": existing["_id"]})
        logger.info(f"Seller {user['email']} updated listing for product {listing.productId}")
        return {
            **serialize_doc(updated),
            "message": "Listing updated successfully",
            "action": "updated"
        }
    
    # CREATE new listing
    listing_doc = {
        "_id": ObjectId(),
        # CANONICAL SSOT: ObjectId references ONLY - NO string IDs, NO denormalized names
        "productId": product_oid,
        "sellerId": seller_oid,
        "createdBy": ObjectId(scope.actor_id) if scope.actor_id else None,
        "categoryId": category_oid,
        "variantId": variant_oid,
        "searchableAttributes": variant.get("attributes", {}),
        # Drafts are always created inactive; publish_listing() activates.
        "status": "inactive",
        "isActive": False,  # SSOT: camelCase
        # Commercial data
        "stock": listing.quantity,
        "moq": listing.moq,
        "maxCapacity": listing.maxCapacity,
        "capacityTimeBasis": listing.capacityTimeBasis,
        "leadTime": listing.leadTime or "7 days",
        "currency": "INR",
        "pricingTiers": pricing_tiers,
        # Pricing fields
        "purchase_price": listing.purchase_price,
        "selling_price": listing.selling_price,
        # Additional seller-specific data
        "sellerRole": listing.sellerRole,
        "specifications": listing.specifications,
        "description": listing.description,
        "images": listing.images,
        "packagingSize": listing.packagingSize,
        "deliveryLocations": listing.deliveryLocations,
        "sellerNotes": listing.sellerNotes,
        # Timestamps
        "createdAt": now,
        "updatedAt": now,
        "lastStockUpdate": None,
        "publishedAt": None
    }
    
    insert_result = await db.sellerListings.insert_one(listing_doc)
    from services.seo_refresh_queue import enqueue_for_product
    await enqueue_for_product(db, product_oid, "listing_created")
    logger.info(f"Seller {user['email']} created new listing for product {listing.productId}")
    return {
        **serialize_doc(listing_doc),
        "message": "Listing created successfully",
        "action": "created"
    }

@api_router.get("/listings/my")
async def get_my_listings(scope=Depends(require_seller_scope("manage_listings"))):
    """
    Get current user's listings from seller_listings collection.
    
    SSOT: Uses seller_listings as the single source of truth.
    """
    seller_oid = ObjectId(scope.seller_id)
    
    pipeline = [
        {"$match": {"sellerId": seller_oid}},
        # Join with products collection
        {"$lookup": {
            "from": "products",
            "localField": "productId",
            "foreignField": "_id",
            "as": "product"
        }},
        {"$unwind": {"path": "$product", "preserveNullAndEmptyArrays": True}},
        # Join with categories for product category info - STRICT camelCase
        {"$lookup": {
            "from": "categories",
            "let": {"catId": "$product.categoryId"},
            "pipeline": [
                {"$match": {"$expr": {"$eq": ["$_id", "$$catId"]}}}
            ],
            "as": "category"
        }},
        {"$unwind": {"path": "$category", "preserveNullAndEmptyArrays": True}},
        {"$sort": {"createdAt": -1}},
        # Project to include useful fields
        {"$project": {
            "_id": 1,
            "productId": 1,
            "sellerId": 1,
            "status": 1,
            "stock": 1,
            "moq": 1,
            "maxCapacity": 1,
            "capacityTimeBasis": 1,
            "leadTime": 1,
            "currency": 1,
            "pricingTiers": 1,
            "sellerRole": 1,
            "specifications": 1,
            "description": 1,
            "images": 1,
            "packagingSize": 1,
            "deliveryLocations": 1,
            "sellerNotes": 1,
            "createdAt": 1,
            "updatedAt": 1,
            "lastStockUpdate": 1,
            "publishedAt": 1,
            # Product info
            "product": {
                "_id": "$product._id",
                "name": "$product.name",
                "family": "$product.family",
                "variant": "$product.variant",
                "slug": "$product.slug",
                "unit": "$product.unit"
            },
            # Category info
            "category": {
                "_id": "$category._id",
                "name": "$category.name"
            }
        }}
    ]
    
    listings = await db.sellerListings.aggregate(pipeline).to_list(100)
    return serialize_doc(listings)

@api_router.put("/listings/{listing_id}")
async def update_listing(listing_id: str, update: ListingUpdate, scope=Depends(require_seller_scope("manage_listings"))):
    """
    Update a seller listing.
    
    SSOT: Uses seller_listings collection exclusively.
    Validates ownership via sellerId.
    """
    # Validate listing_id format
    if not ObjectId.is_valid(listing_id):
        raise HTTPException(status_code=400, detail="Invalid listing ID format")
    
    seller_oid = ObjectId(scope.seller_id)
    listing_oid = ObjectId(listing_id)
    
    # Verify listing exists and belongs to user
    listing = await db.sellerListings.find_one({
        "_id": listing_oid,
        "sellerId": seller_oid
    })
    
    if not listing:
        # Check if listing exists at all
        exists = await db.sellerListings.find_one({"_id": listing_oid})
        if exists:
            raise HTTPException(status_code=403, detail="Not authorized to update this listing")
        raise HTTPException(status_code=404, detail="Listing not found")
    
    # Build update document
    update_dict = {}
    update_data = update.dict(exclude_none=True)
    
    # Map fields to SSOT schema
    field_mapping = {
        "specifications": "specifications",
        "description": "description",
        "images": "images",
        "quantity": "stock",
        "moq": "moq",
        "maxCapacity": "maxCapacity",
        "capacity_time_basis": "capacityTimeBasis",
        "sellerRole": "sellerRole",
        "leadTime": "leadTime",
        "packagingSize": "packagingSize",
        "deliveryLocations": "deliveryLocations",
        "sellerNotes": "sellerNotes",
        "stockStatus": "stockStatus"
    }
    
    for old_key, new_key in field_mapping.items():
        if old_key in update_data and update_data[old_key] is not None:
            update_dict[new_key] = update_data[old_key]
    
    # Handle pricing_slabs -> pricingTiers conversion
    if "pricingSlabs" in update_data and update_data["pricingSlabs"]:
        pricing_tiers = []
        for slab in update_data["pricingSlabs"]:
            if isinstance(slab, dict):
                # Handle multiple field name formats (frontend sends minQty, backend model has minQuantity)
                min_qty = slab.get("minQty") or slab.get("minQuantity") or slab.get("min_quantity") or 1
                max_qty = slab.get("maxQty") or slab.get("maxQuantity") or slab.get("max_quantity")
                price = slab.get("pricePerUnit") or slab.get("price_per_unit") or 0
                pricing_tiers.append({
                    "minQty": min_qty,
                    "maxQty": max_qty,
                    "pricePerUnit": price
                })
            else:
                # Handle Pydantic model objects
                pricing_tiers.append({
                    "minQty": getattr(slab, 'minQty', getattr(slab, 'minQuantity', getattr(slab, 'min_quantity', 1))),
                    "maxQty": getattr(slab, 'maxQty', getattr(slab, 'maxQuantity', getattr(slab, 'max_quantity', None))),
                    "pricePerUnit": getattr(slab, 'pricePerUnit', getattr(slab, 'price_per_unit', 0))
                })
        update_dict["pricingTiers"] = pricing_tiers
    
    if not update_dict:
        # No fields to update, return current listing
        return serialize_doc(listing)
    
    update_dict["updatedAt"] = datetime.now(timezone.utc)
    update_dict["updatedBy"] = ObjectId(scope.actor_id) if scope.actor_id else None
    
    update_result = await db.sellerListings.update_one(
        {"_id": listing_oid, "sellerId": seller_oid},
        {"$set": update_dict}
    )
    if update_result.matched_count > 0:
        from services.seo_refresh_queue import enqueue_for_product
        await enqueue_for_product(db, listing.get("productId"), "listing_route_updated")
    
    updated_listing = await db.sellerListings.find_one({"_id": listing_oid})
    return serialize_doc(updated_listing)

@api_router.post("/listings/{listing_id}/update-stock")
async def update_stock(listing_id: str, scope=Depends(require_seller_scope("manage_inventory"))):
    user = scope.user
    """
    Confirm stock values for the day (UPDATE button).
    
    SSOT: Uses seller_listings collection exclusively.
    """
    seller_oid = ObjectId(scope.seller_id)
    listing_oid = ObjectId(listing_id)
    
    # Verify listing exists and belongs to user
    listing = await db.sellerListings.find_one({
        "_id": listing_oid,
        "sellerId": seller_oid
    })
    
    if not listing:
        exists = await db.sellerListings.find_one({"_id": listing_oid})
        if exists:
            raise HTTPException(status_code=403, detail="Not authorized")
        raise HTTPException(status_code=404, detail="Listing not found")
    
    now = datetime.now(timezone.utc)
    await db.sellerListings.update_one(
        {"_id": listing_oid, "sellerId": seller_oid},
        {"$set": {
            "lastStockUpdate": now,
            "updatedAt": now
        }}
    )
    
    # Cancel any pending notifications for this listing
    await db.notifications.update_many(
        {"listingId": listing_oid, "status": "pending"},
        {"$set": {"status": "cancelled"}}
    )
    
    return {"message": "Stock updated successfully", "updatedAt": now.isoformat()}

@api_router.post("/listings/{listing_id}/publish")
async def publish_listing(listing_id: str, user: dict = Depends(require_verified_user), scope=Depends(require_seller_scope("manage_listings"))):
    """
    Publish a draft listing (set status to active).
    
    ENTERPRISE GRADE VALIDATION:
    1. Check GST verification
    2. Check seller account status
    3. Validate listing completeness (all mandatory fields)
    4. Only then allow publishing
    
    SSOT: Uses sellerListings collection exclusively.
    """
    seller_oid = ObjectId(scope.seller_id)
    listing_oid = ObjectId(listing_id)
    
    # Verify listing exists and belongs to user
    listing = await db.sellerListings.find_one({
        "_id": listing_oid,
        "sellerId": seller_oid
    })
    
    if not listing:
        exists = await db.sellerListings.find_one({"_id": listing_oid})
        if exists:
            raise HTTPException(status_code=403, detail="Not authorized")
        raise HTTPException(status_code=404, detail="Listing not found")
    
    # Check if user has GST verification (required for first publish)
    user_doc = await db.users.find_one({"_id": seller_oid})
    gst = user_doc.get("gst", {})
    if not gst.get("number"):
        raise HTTPException(status_code=400, detail="GST number required to publish")
    
    # Apply centralized publication eligibility policy
    from services.publication_eligibility import seller_is_publishable
    if not seller_is_publishable(user_doc):
        raise HTTPException(
            status_code=403, 
            detail="Seller is not eligible to publish listings"
        )
    
    # Check seller account status (fail closed: allowlist, missing/unknown denied)
    seller_status = user_doc.get("sellerStatus")
    if seller_status not in ("active", "approved"):
        raise HTTPException(status_code=403, detail="Seller account is not active")
    
    # ENTERPRISE GRADE: Validate all mandatory fields
    required_fields = {
        "pricingTiers": {
            "check": lambda v: v and len(v) > 0,
            "message": "At least one pricing tier required"
        },
        "moq": {
            "check": lambda v: v and v > 0,
            "message": "MOQ (Minimum Order Quantity) must be greater than 0"
        },
        "stock": {
            "check": lambda v: v and v > 0,
            "message": "Stock quantity must be greater than 0"
        },
        "maxCapacity": {
            "check": lambda v: v and v > 0,
            "message": "Maximum capacity must be greater than 0"
        },
        "images": {
            "check": lambda v: v and len(v) > 0,
            "message": "At least one product image required"
        },
        "variantId": {
            "check": lambda v: v is not None,
            "message": "Product variant must be linked"
        }
    }
    
    missing_fields = []
    field_errors = {}
    
    for field, config in required_fields.items():
        value = listing.get(field)
        if not config["check"](value):
            missing_fields.append(field)
            field_errors[field] = config["message"]
    
    if missing_fields:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Listing is incomplete and cannot be published",
                "missingFields": missing_fields,
                "fieldErrors": field_errors,
                "message": f"Please complete the following fields before publishing: {', '.join(missing_fields)}"
            }
        )
    
    now = datetime.now(timezone.utc)
    # Drafts are created with isActive=False (see create_listing). Publication
    # policy (services/publication_eligibility.py: listing_is_publishable) requires
    # status == "active" AND isActive is True, so publishing must set both or the
    # listing stays publicly invisible despite a 200 response.
    publish_result = await db.sellerListings.update_one(
        {"_id": listing_oid, "sellerId": seller_oid},
        {"$set": {
            "status": "active",
            "isActive": True,
            "publishedAt": now,
            "lastStockUpdate": now,
            "updatedAt": now
        }}
    )
    if publish_result.matched_count > 0:
        from services.seo_refresh_queue import enqueue_for_product
        await enqueue_for_product(db, listing.get("productId"), "listing_published")
        await _refresh_seller_city_counts(db, seller_oid)
    
    return {"message": "Listing published successfully", "status": "active", "publishedAt": now.isoformat()}


@api_router.post("/listings/{listing_id}/unpublish")
async def unpublish_listing(listing_id: str, scope=Depends(require_seller_scope("manage_listings"))):
    user = scope.user
    """
    Unpublish an active listing — sets status to 'draft'.
    The listing becomes invisible to public but remains visible to the seller.
    """
    seller_oid = ObjectId(scope.seller_id)
    listing_oid = ObjectId(listing_id)

    listing = await db.sellerListings.find_one({
        "_id": listing_oid,
        "sellerId": seller_oid
    })

    if not listing:
        exists = await db.sellerListings.find_one({"_id": listing_oid})
        if exists:
            raise HTTPException(status_code=403, detail="Not authorized")
        raise HTTPException(status_code=404, detail="Listing not found")

    if listing.get("status") not in ("active", "paused"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot unpublish a listing with status '{listing.get('status')}'. Only active or paused listings can be moved to draft."
        )

    now = datetime.now(timezone.utc)
    unpublish_result = await db.sellerListings.update_one(
        {"_id": listing_oid, "sellerId": seller_oid},
        {"$set": {
            "status": "draft",
            "updatedAt": now
        }}
    )
    if unpublish_result.matched_count > 0:
        from services.seo_refresh_queue import enqueue_for_product
        await enqueue_for_product(db, listing.get("productId"), "listing_unpublished")
        await _refresh_seller_city_counts(db, seller_oid)

    logger.info(f"[SELLER] Listing {listing_id} unpublished (moved to draft) by seller {user.get('email')}")
    return {"message": "Listing moved to draft", "status": "draft"}


@api_router.delete("/listings/{listing_id}")
async def delete_listing(listing_id: str, user: dict = Depends(require_verified_user), scope=Depends(require_seller_scope("manage_listings"))):
    """
    Soft-delete a seller listing (requires email verification).
    
    ARCHITECTURE: Sets isActive=false and status="archived"
    - Never hard-deletes to preserve data integrity
    - Master product remains unchanged
    
    SSOT: Uses seller_listings collection exclusively.
    """
    seller_oid = ObjectId(scope.seller_id)
    listing_oid = ObjectId(listing_id)
    
    # Verify listing exists and belongs to user
    listing = await db.sellerListings.find_one({
        "_id": listing_oid,
        "sellerId": seller_oid
    })
    
    if not listing:
        exists = await db.sellerListings.find_one({"_id": listing_oid})
        if exists:
            raise HTTPException(status_code=403, detail="Not authorized")
        raise HTTPException(status_code=404, detail="Listing not found")
    
    # Soft-delete via isActive=false and status="archived"
    now = datetime.now(timezone.utc)
    archive_result = await db.sellerListings.update_one(
        {"_id": listing_oid, "sellerId": seller_oid},
        {"$set": {
            "status": "archived",
            "isActive": False,
            "isDeleted": True,  # Additional flag for extra safety
            "deletedAt": now,
            "updatedAt": now
        }}
    )
    if archive_result.matched_count > 0:
        from services.seo_refresh_queue import enqueue_for_product
        await enqueue_for_product(db, listing.get("productId"), "listing_archived")
        await _refresh_seller_city_counts(db, seller_oid)
    
    # Clear any search caches to ensure deleted listing doesn't appear
    # (Enterprise search service has its own cache)
    try:
        from services.enterprise_search_service import EnterpriseSearchService
        search_service = EnterpriseSearchService(db)
        if hasattr(search_service, 'clear_cache'):
            search_service.clear_cache()
        logger.info(f"Listing {listing_id} archived and search cache cleared")
    except Exception as e:
        logger.warning(f"Could not clear search cache after listing delete: {e}")
    
    return {"message": "Listing archived successfully", "status": "archived"}

# ============== SEARCH ENDPOINTS ==============

@api_router.post("/search")
async def search_listings(search: SearchQuery):
    """
    Search listings with intelligent parsing and location-based ranking.
    
    SSOT: Uses seller_listings collection exclusively.
    """
    from services.publication_eligibility import (
        product_visibility_stage,
        publishable_seller_match,
    )
    query_text = search.query.lower().strip()
    
    # Build search filter - SSOT: Use status="active" instead of is_draft=False
    # Canonical public listing predicate: status active AND isActive is True.
    match_filter = {"status": "active", "isActive": True}
    
    # Text search on product names and specifications
    if query_text:
        match_filter["$or"] = [
            {"description": {"$regex": query_text, "$options": "i"}},
            {"specifications": {"$regex": query_text, "$options": "i"}}
        ]
    
    if search.category_id:
        # Get product IDs in this category.
        # SSOT: products are written with `categoryId` (ObjectId); `category_id` is
        # never written, so filtering on it returned zero products and the whole
        # category-filtered search came back empty. The dual read below keeps the
        # documented compatibility pattern already used by /products/by-category
        # and admin_list_categories, so legacy rows carrying the old key survive.
        search_cat_oid = ObjectId(search.category_id)
        products = await db.products.find({
            "$or": [
                {"categoryId": search_cat_oid},
                {"category_id": str(search.category_id)}
            ]
        }).to_list(500)
        product_ids = [p["_id"] for p in products]
        match_filter["productId"] = {"$in": product_ids}
    
    if search.min_quantity:
        match_filter["stock"] = {"$gte": search.min_quantity}
    
    pipeline = [
        {"$match": match_filter},
        # SSOT: Use productId (ObjectId) for lookup
        {"$lookup": {
            "from": "products",
            "localField": "productId",
            "foreignField": "_id",
            "as": "product"
        }},
        {"$unwind": {"path": "$product", "preserveNullAndEmptyArrays": True}},
        # Conditions 1-3 of the public policy: the product record must exist and
        # must not be soft-deleted. Enforced with the shared filter HERE, before
        # sorting and the $limit below, so a page is never filled by listings
        # that can never be shown. The product's own isActive and its SEO fields
        # are not visibility restrictions.
        product_visibility_stage("product"),
        # SSOT: Use sellerId (ObjectId) for lookup
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller"
        }},
        {"$unwind": {"path": "$seller", "preserveNullAndEmptyArrays": True}},
        # Publication policy: the seller must satisfy the full public seller policy
        # via publishable_seller_match() (see services/publication_eligibility.py);
        # gst.verified alone does not authorise discovery.
        {"$match": publishable_seller_match("seller")},
        {"$lookup": {
            "from": "categories",
            "localField": "product.categoryId",
            "foreignField": "_id",
            "as": "category"
        }},
        {"$unwind": {"path": "$category", "preserveNullAndEmptyArrays": True}}
    ]
    
    # Add text search on product name
    if query_text:
        pipeline.insert(1, {
            "$match": {
                "$or": [
                    {"product.name": {"$regex": query_text, "$options": "i"}},
                    {"description": {"$regex": query_text, "$options": "i"}}
                ]
            }
        })
    
    # Location filtering
    if not search.expand_to_all_india and (search.city or search.state):
        location_filter = {}
        if search.city:
            location_filter["seller.city"] = {"$regex": search.city, "$options": "i"}
        elif search.state:
            location_filter["seller.state"] = {"$regex": search.state, "$options": "i"}
        pipeline.append({"$match": location_filter})
    
    # Sort by lastStockUpdate (freshness) then by price
    pipeline.append({"$sort": {"lastStockUpdate": -1}})
    pipeline.append({"$limit": 50})
    
    # SSOT: Use seller_listings collection
    listings = await db.sellerListings.aggregate(pipeline).to_list(50)
    
    # Calculate distances and mask vendor info
    results = []
    for listing in listings:
        seller = listing.get("seller", {})
        
        # Calculate distance if coordinates available
        distance = None
        if search.latitude and search.longitude and seller.get("latitude") and seller.get("longitude"):
            distance = calculate_distance(
                search.latitude, search.longitude,
                seller["latitude"], seller["longitude"]
            )
        
        # Calculate "updated X days ago" - SSOT: Use lastStockUpdate
        last_update = listing.get("lastStockUpdate", listing.get("last_stock_update"))
        if last_update:
            if isinstance(last_update, str):
                last_update = datetime.fromisoformat(last_update.replace('Z', '+00:00'))
            days_ago = (datetime.now(timezone.utc) - last_update).days
            update_status = "Updated today" if days_ago == 0 else f"Updated {days_ago} days ago"
        else:
            update_status = "Not updated"
        
        # SSOT: Map field names to standard schema
        result = {
            "_id": str(listing["_id"]),
            "productId": str(listing.get("productId", listing.get("productId", ""))),
            "productName": listing.get("product", {}).get("name", ""),
            "categoryName": listing.get("category", {}).get("name", ""),
            "sellerRole": listing.get("sellerRole", listing.get("sellerRole", "")),
            "sellerArea": seller.get("city", ""),
            "sellerState": seller.get("state", ""),
            "sellerBadgeType": seller.get("badgeType", "none"),
            "distanceKm": round(distance, 1) if distance else None,
            "specifications": listing.get("specifications", {}),
            "description": listing.get("description", ""),
            "images": listing.get("images", [])[:1],  # Show only first image in search
            "quantity": listing.get("stock", listing.get("quantity", 0)),
            "moq": listing.get("moq", 0),
            "maxCapacity": listing.get("maxCapacity", listing.get("maxCapacity", 0)),
            "capacity_time_basis": listing.get("capacityTimeBasis", listing.get("capacity_time_basis", "day")),
            "pricingSlabs": listing.get("pricingTiers", listing.get("pricingSlabs", []))[:3],  # Show 2-3 slabs
            "updateStatus": update_status,
            "isFavourite": False  # Will be updated by frontend if user is logged in
        }
        results.append(result)
    
    # Sort by distance if available
    if search.latitude and search.longitude:
        results.sort(key=lambda x: (x["distanceKm"] or 99999, x["updateStatus"]))
    
    # Check if we should suggest expanding search
    no_results_nearby = len(results) == 0 and not search.expand_to_all_india
    
    return {
        "results": results,
        "total": len(results),
        "no_results_nearby": no_results_nearby,
        "searchScope": "all_india" if search.expand_to_all_india else (search.city or search.state or "nearby")
    }

# ============== DEDUPLICATED PRODUCT SEARCH (NEW) ==============

@api_router.post("/search/products")
@limiter.limit("30/minute")
async def search_products_deduplicated(request: Request, search: SearchQuery):
    """
    Product-level search with deduplication.
    Returns ONE product card per product with multiple sellers nested inside.
    Uses seller_listings collection for active listings.
    """
    query_text = search.query.lower().strip() if search.query else ""
    
    from services.publication_eligibility import (
        product_visibility_stage,
        publishable_seller_match,
    )

    # Build search filter for seller_listings - SSOT: camelCase
    match_filter = {"status": "active", "isActive": True}
    
    if search.category_id:
        # SSOT: categoryId is ObjectId in seller_listings
        try:
            match_filter["categoryId"] = ObjectId(search.category_id)
        except:
            match_filter["categoryId"] = search.category_id
    
    # Aggregation pipeline for deduplicated product search - SSOT: camelCase fields
    pipeline = [
        {"$match": match_filter},
        # Lookup product info (for name, slug, description)
        {"$lookup": {
            "from": "products",
            "localField": "productId",
            "foreignField": "_id",
            "as": "product"
        }},
        {"$unwind": {"path": "$product", "preserveNullAndEmptyArrays": False}},
        # Lookup seller info from users
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller"
        }},
        {"$unwind": {"path": "$seller", "preserveNullAndEmptyArrays": True}},
        # Publication policy: the seller behind the listing must satisfy all nine
        # public conditions (services/publication_eligibility.seller_visibility_gates),
        # not GST alone. A missing users document never matches (the $unwind above
        # kept it optional), and a non-Boolean gst.verified never matches.
        # Same predicate as /api/products and /api/search; no governance field.
        {"$match": publishable_seller_match("seller")},
        # Conditions 1-3 of the public policy: the product record must exist and
        # must not be soft-deleted, applied with the shared filter before the
        # grouping, sort and $limit below.
        product_visibility_stage("product"),
        # Lookup category info
        {"$lookup": {
            "from": "categories",
            "localField": "categoryId",
            "foreignField": "_id",
            "as": "category"
        }},
        {"$unwind": {"path": "$category", "preserveNullAndEmptyArrays": True}}
    ]
    
    # Add text search on product name
    if query_text:
        pipeline.append({
            "$match": {
                "$or": [
                    {"product.name": {"$regex": query_text, "$options": "i"}},
                    {"description": {"$regex": query_text, "$options": "i"}},
                    {"category.name": {"$regex": query_text, "$options": "i"}}
                ]
            }
        })
    
    # Location filtering
    if search.city or search.state:
        location_filter = {}
        if search.city:
            location_filter["seller.city"] = {"$regex": search.city, "$options": "i"}
        elif search.state:
            location_filter["seller.state"] = {"$regex": search.state, "$options": "i"}
        pipeline.append({"$match": location_filter})
    
    # Group by product - ONE product card with multiple sellers - SSOT: camelCase
    pipeline.append({
        "$group": {
            "_id": "$productId",
            "productName": {"$first": "$product.name"},
            "productSlug": {"$first": "$product.slug"},
            "category_id": {"$first": {"$toString": "$categoryId"}},
            "categoryName": {"$first": "$category.name"},
            "description": {"$first": "$description"},
            "images": {"$first": "$images"},
            "sellers": {
                "$push": {
                    "listingId": {"$toString": "$_id"},
                    "sellerId": {"$toString": "$sellerId"},
                    "businessName": "$seller.businessName",
                    "city": "$seller.city",
                    "state": "$seller.state",
                    "badgeType": {"$ifNull": ["$seller.badgeType", "none"]},
                    "pricingTiers": "$pricingTiers",
                    "stock": "$stock",
                    "productType": {"$ifNull": ["$productType", "single"]},
                    "specifications": "$specifications"
                }
            },
            "minPrice": {"$min": {"$arrayElemAt": ["$pricingTiers.price", 0]}},
            # Distinct eligible sellers, not listing rows: one seller with several
            # listings for the product counts once (matches /api/products).
            "seller_ids": {"$addToSet": "$sellerId"}
        }
    })
    
    # sellerCount is derived from the distinct set after grouping so the field can
    # never report a listing count under a seller-count name.
    pipeline.append({"$set": {"sellerCount": {"$size": "$seller_ids"}}})

    # Sort products by seller count and minimum price
    pipeline.append({"$sort": {"sellerCount": -1, "minPrice": 1}})
    pipeline.append({"$limit": 50})
    
    products_raw = await db.sellerListings.aggregate(pipeline).to_list(50)
    
    # Format response
    products = []
    for p in products_raw:
        prod_id = p.get("_id")
        products.append({
            "productId": str(prod_id) if prod_id else None,
            "productName": p.get("productName"),
            "productSlug": p.get("productSlug"),
            "category_id": p.get("category_id"),
            "categoryName": p.get("categoryName"),
            "description": p.get("description"),
            "images": p.get("images", []),
            "sellers": p.get("sellers", []),
            "minPrice": p.get("minPrice"),
            "sellerCount": p.get("sellerCount", 0)
        })
    
    return {
        "products": products,
        "total": len(products),
        "query": search.query
    }


# Track search in background (non-blocking)
async def _track_search_background(keyword: str, city: str, products: list):
    """Track search asynchronously to not block response."""
    try:
        from services.search_analytics_service import create_search_analytics_service
        service = create_search_analytics_service(db)
        
        first_product_id = None
        if products and len(products) > 0:
            try:
                first_product_id = ObjectId(products[0].get("_id"))
            except:
                pass
        
        await service.track_search(
            keyword=keyword,
            city=city,
            product_matched=first_product_id,
            results_count=len(products)
        )
    except Exception as e:
        logger.debug(f"Search tracking failed: {e}")

@api_router.get("/listings/{listing_id}")
async def get_listing_detail(
    listing_id: str,
    user: dict = Depends(get_current_user)
):
    """
    Get listing details (masked vendor info unless enquiry confirmed).
    
    SSOT: Uses sellerListings collection exclusively.
    
    Returns:
        - 200: Listing details with masked/revealed vendor info
        - 400: Invalid listing ID format
        - 404: Listing not found
    """
    from services.publication_eligibility import publishable_seller_match
    # STEP 1: Validate ObjectId format
    try:
        listing_oid = ObjectId(listing_id)
    except Exception:
        logger.warning(f"Invalid listing_id format: {listing_id}")
        raise HTTPException(
            status_code=400, 
            detail={
                "error_code": "INVALID_OBJECT_ID",
                "field": "listing_id",
                "message": "Invalid listing ID format"
            }
        )
    
    try:
        # STEP 2: Build aggregation pipeline with proper field names
        pipeline = [
            {"$match": {"_id": listing_oid}},
            # SSOT: Use productId (ObjectId) for lookup
            {"$lookup": {
                "from": "products",
                "localField": "productId",
                "foreignField": "_id",
                "as": "product"
            }},
            {"$unwind": {"path": "$product", "preserveNullAndEmptyArrays": True}},
            # SSOT: Use sellerId (ObjectId) for lookup
            {"$lookup": {
                "from": "users",
                "localField": "sellerId",
                "foreignField": "_id",
                "as": "seller"
            }},
            {"$unwind": {"path": "$seller", "preserveNullAndEmptyArrays": True}},
            # Public visibility: full public seller policy via publishable_seller_match().
            # A missing seller document cannot satisfy it, so it fails closed.
            {"$match": publishable_seller_match("seller")},
            {"$lookup": {
                "from": "categories",
                "localField": "product.categoryId",  # SSOT: camelCase
                "foreignField": "_id",
                "as": "category"
            }},
            {"$unwind": {"path": "$category", "preserveNullAndEmptyArrays": True}}
        ]
        
        # STEP 3: Execute query with defensive handling
        listings = await db.sellerListings.aggregate(pipeline).to_list(1)
        
        # STEP 4: Check result exists BEFORE accessing
        if not listings:
            raise HTTPException(
                status_code=404, 
                detail={
                    "error_code": "LISTING_NOT_FOUND",
                    "message": "Listing not found"
                }
            )
        
        listing = listings[0]
        seller = listing.get("seller") or {}
        product = listing.get("product") or {}
        category = listing.get("category") or {}
        
        # STEP 5: Check if vendor details should be revealed
        reveal_vendor = False
        if user and user.get("_id"):
            try:
                user_oid = ObjectId(user["_id"]) if isinstance(user["_id"], str) else user["_id"]
                enquiry = await db.inquiries.find_one({
                    "listingId": listing_oid,
                    "buyerId": user_oid,
                    "status": "confirmed"
                })
                reveal_vendor = enquiry is not None
            except Exception as e:
                logger.warning(f"Error checking enquiry: {e}")
                reveal_vendor = False
        
        # STEP 6: Calculate update status - SSOT: Use lastStockUpdate
        update_status = "Not updated"
        last_update = listing.get("lastStockUpdate")
        if last_update:
            try:
                if isinstance(last_update, str):
                    last_update = datetime.fromisoformat(last_update.replace('Z', '+00:00'))
                days_ago = (datetime.now(timezone.utc) - last_update).days
                update_status = "Updated today" if days_ago == 0 else f"Updated {days_ago} days ago"
            except Exception:
                update_status = "Not updated"
        
        # STEP 7: Build response with safe field access
        result = {
            "_id": str(listing["_id"]),
            "productId": str(listing.get("productId", "")),
            "productName": product.get("name", ""),
            "productUnit": product.get("unit", "pieces"),
            "productType": listing.get("productType", "single"),
            "categoryName": category.get("name", ""),
            "sellerRole": listing.get("sellerRole", ""),
            "sellerArea": seller.get("city", ""),
            "sellerState": seller.get("state", ""),
            "specifications": listing.get("specifications") or listing.get("attributes") or {},
            "description": listing.get("description", ""),
            "images": listing.get("images") or [],
            "quantity": listing.get("stock") or listing.get("quantity") or 0,
            "moq": listing.get("moq") or 0,
            "maxCapacity": listing.get("maxCapacity") or 0,
            "capacityTimeBasis": listing.get("capacityTimeBasis", "day"),
            "pricingSlabs": listing.get("pricingTiers") or listing.get("pricingSlabs") or [],
            "updateStatus": update_status,
            "vendorRevealed": reveal_vendor
        }
        
        # STEP 8: Add vendor details only if revealed
        if reveal_vendor:
            result["vendor"] = {
                "businessName": seller.get("businessName", ""),
                "phone": seller.get("phone", ""),
                "email": seller.get("email", ""),
                "address": seller.get("address", ""),
                "gstNumber": seller.get("gstNumber", "")
            }
        
        # ENTERPRISE STANDARD: Always serialize before return
        return success_response(result)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Listing fetch failed for {listing_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={
                "error_code": "LISTING_FETCH_FAILED",
                "message": "Failed to fetch listing"
            }
        )

# ============== ENQUIRY ENDPOINTS ==============

@api_router.post("/enquiries")
async def create_enquiry(enquiry: EnquiryCreate, user: dict = Depends(require_verified_user)):
    """Create a new enquiry - SSOT: Uses seller_listings collection"""
    # SSOT: Use seller_listings collection
    listing = await db.sellerListings.find_one({"_id": ObjectId(enquiry.listingId)})
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    
    # SSOT: Use sellerId (ObjectId) - CANONICAL FIELD NAME
    seller_oid = listing.get("sellerId")  # SSOT: camelCase
    if not seller_oid:
        raise HTTPException(status_code=500, detail="Invalid listing: missing sellerId")
    
    seller = await db.users.find_one({"_id": seller_oid})
    if seller:
        subscription = seller.get("subscription", {})
        if subscription.get("status") == "expired":
            # Check enquiry limit
            if subscription.get("enquiriesThisMonth", 0) >= 5:
                raise HTTPException(
                    status_code=400,
                    detail="This seller has reached their monthly enquiry limit. Please try again next month."
                )
    
    enquiry_doc = {
        "_id": ObjectId(),
        "listingId": ObjectId(enquiry.listingId),
        "buyerId": ObjectId(user["_id"]),
        "sellerId": seller_oid,  # SSOT: Store as ObjectId
        "quantity": enquiry.quantity,
        "message": enquiry.message,
        "status": "sent",  # sent, confirmed, closed
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc)
    }
    
    await db.inquiries.insert_one(enquiry_doc)
    
    # Increment seller's enquiry count if expired subscription
    if seller and seller.get("subscription", {}).get("status") == "expired":
        await db.users.update_one(
            {"_id": seller_oid},  # SSOT: Use seller_oid (already extracted from listing.sellerId)
            {"$inc": {"subscription.enquiriesThisMonth": 1}}
        )
    
    # Get seller phone for WhatsApp
    seller_phone = seller.get("phone", "") if seller else ""
    
    # Generate WhatsApp message - SSOT: Use productId (camelCase)
    product_oid = listing.get("productId")
    product = await db.products.find_one({"_id": product_oid}) if product_oid else None
    product_name = product.get("name", "Product") if product else "Product"
    
    # Get business name safely
    business_name = user.get("profile", {}).get("businessName", "") or ""
    
    whatsapp_message = f"Hi, I'm interested in your {product_name}.\n\nQuantity: {enquiry.quantity}\n"
    if enquiry.message:
        whatsapp_message += f"Message: {enquiry.message}\n"
    whatsapp_message += f"\nFrom: {business_name}\nSent via B2B Marketplace"
    
    return {
        "enquiry_id": str(enquiry_doc["_id"]),
        "message": "Enquiry sent successfully",
        "whatsappLink": f"https://wa.me/{seller_phone}?text={whatsapp_message}" if seller_phone else None
    }

@api_router.get("/enquiries/sent")
async def get_sent_enquiries(user: dict = Depends(require_auth)):
    """Get enquiries sent by current user"""
    pipeline = [
        {"$match": {"buyerId": ObjectId(user["_id"])}},
        {"$lookup": {
            "from": "listings",
            "localField": "listingId",
            "foreignField": "_id",
            "as": "listing"
        }},
        {"$unwind": {"path": "$listing", "preserveNullAndEmptyArrays": True}},
        {"$lookup": {
            "from": "products",
            "localField": "listing.product_id",
            "foreignField": "_id",
            "as": "product"
        }},
        {"$unwind": {"path": "$product", "preserveNullAndEmptyArrays": True}},
        {"$sort": {"createdAt": -1}}
    ]
    
    enquiries = await db.inquiries.aggregate(pipeline).to_list(100)
    return serialize_doc(enquiries)

@api_router.get("/enquiries/received")
async def get_received_enquiries(scope=Depends(require_seller_scope("view_enquiries"))):
    """Get enquiries received by current user (as seller)"""
    pipeline = [
        {"$match": {"sellerId": ObjectId(scope.seller_id)}},
        {"$lookup": {
            "from": "sellerListings",
            "localField": "listingId",
            "foreignField": "_id",
            "as": "listing"
        }},
        {"$unwind": {"path": "$listing", "preserveNullAndEmptyArrays": True}},
        {"$lookup": {
            "from": "products",
            "localField": "listing.productId",
            "foreignField": "_id",
            "as": "product"
        }},
        {"$unwind": {"path": "$product", "preserveNullAndEmptyArrays": True}},
        {"$lookup": {
            "from": "users",
            "localField": "buyerId",
            "foreignField": "_id",
            "as": "buyer"
        }},
        {"$unwind": {"path": "$buyer", "preserveNullAndEmptyArrays": True}},
        {"$sort": {"createdAt": -1}}
    ]
    
    enquiries = await db.inquiries.aggregate(pipeline).to_list(100)
    return serialize_doc(enquiries)

@api_router.put("/enquiries/{enquiry_id}/confirm")
async def confirm_enquiry(enquiry_id: str, scope=Depends(require_seller_scope("view_enquiries"))):
    """Confirm an enquiry (seller action) - with proper type handling"""
    user = scope.user
    # CRITICAL FIX: Validate ObjectId format first
    try:
        enquiry_oid = ObjectId(enquiry_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid enquiry ID format")
    
    enquiry = await db.inquiries.find_one({"_id": enquiry_oid})
    if not enquiry:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    
    # CRITICAL FIX: Normalize both IDs to string for comparison
    seller_id = enquiry.get("sellerId")
    user_id = scope.seller_id
    
    # Convert to string for safe comparison
    if isinstance(seller_id, ObjectId):
        seller_id = str(seller_id)
    elif seller_id is None:
        raise HTTPException(status_code=400, detail="Enquiry has no seller assigned")
    else:
        seller_id = str(seller_id)
    
    if isinstance(user_id, ObjectId):
        user_id = str(user_id)
    else:
        user_id = str(user_id)
    
    if seller_id != user_id:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    await db.inquiries.update_one(
        {"_id": enquiry_oid},
        {"$set": {"status": "confirmed", "updatedAt": datetime.now(timezone.utc)}}
    )
    
    # Create notification for inventory update prompt
    # Store user_id as ObjectId for consistency
    notification_seller_id = enquiry["sellerId"] if isinstance(enquiry["sellerId"], ObjectId) else ObjectId(enquiry["sellerId"])
    await db.notifications.insert_one({
        "_id": ObjectId(),
        "userId": notification_seller_id,  # SSOT: camelCase
        "listingId": enquiry.get("listingId"),
        "type": "inventory_update_prompt",
        "message": "You confirmed an enquiry. Consider updating your inventory.",
        "status": "pending",
        "createdAt": datetime.now(timezone.utc)
    })
    
    return {"message": "Enquiry confirmed. Buyer can now see your contact details."}

@api_router.put("/enquiries/{enquiry_id}/close")
async def close_enquiry(enquiry_id: str, user: dict = Depends(require_auth)):
    """Close an enquiry - with proper type handling"""
    # CRITICAL FIX: Validate ObjectId format first
    try:
        enquiry_oid = ObjectId(enquiry_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid enquiry ID format")
    
    enquiry = await db.inquiries.find_one({"_id": enquiry_oid})
    if not enquiry:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    
    # CRITICAL FIX: Normalize all IDs to string for comparison
    seller_id = enquiry.get("sellerId")
    buyer_id = enquiry.get("buyerId")
    user_id = user.get("_id")
    
    # Convert to string for safe comparison
    if isinstance(seller_id, ObjectId):
        seller_id = str(seller_id)
    else:
        seller_id = str(seller_id) if seller_id else ""
    
    if isinstance(buyer_id, ObjectId):
        buyer_id = str(buyer_id)
    else:
        buyer_id = str(buyer_id) if buyer_id else ""
    
    if isinstance(user_id, ObjectId):
        user_id = str(user_id)
    else:
        user_id = str(user_id)
    
    if seller_id != user_id and buyer_id != user_id:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    await db.inquiries.update_one(
        {"_id": enquiry_oid},
        {"$set": {"status": "closed", "updatedAt": datetime.now(timezone.utc)}}
    )
    
    return {"message": "Enquiry closed"}

# ============== B2B INQUIRY SYSTEM (Standardized) ==============

class InquiryCreate(BaseModel):
    """SSOT: All fields use camelCase - Buyer creates an inquiry for a product/seller"""
    productId: Optional[str] = Field(None, description="Product ID from products collection")
    sellerId: str = Field(..., description="Seller ID")
    listingId: Optional[str] = Field(None, description="Optional: specific listing ID")
    quantity: int = Field(..., ge=1)
    message: Optional[str] = Field(None, max_length=1000, description="Buyer's message/requirement")
    buyerType: Literal["trader", "contractor", "oem", "manufacturer", "other"] = "other"
    locationCity: Optional[str] = Field(None, max_length=100)
    locationState: Optional[str] = Field(None, max_length=100)
    # Raw material calculation data
    calculationData: Optional[dict] = Field(None, description="Calculation data for raw material inquiries (material, shape, dimensions, weight, price)")

# NEW: Standardized inquiry creation endpoint
@api_router.post("/inquiries")
async def create_inquiry(
    inquiry: InquiryCreate, 
    user: dict = Depends(require_auth)
):
    """
    Create a new inquiry from buyer to seller.
    Standardized endpoint replacing /inquiries/b2b.
    
    Buyer info is stored but MASKED until seller accepts.
    
    SSOT POLICY: All foreign keys stored as ObjectId.
    """
    # SSOT: Convert user._id to ObjectId (may come as string from serialization)
    buyer_id = ObjectId(user.get("_id")) if isinstance(user.get("_id"), str) else user.get("_id")
    
    # SSOT: Validate and convert sellerId to ObjectId
    try:
        seller_oid = ObjectId(inquiry.sellerId)
        seller = await db.users.find_one({"_id": seller_oid})
        if not seller:
            raise HTTPException(status_code=404, detail="Seller not found")
    except Exception as e:
        logger.error(f"Invalid sellerId: {inquiry.sellerId}, error: {e}")
        raise HTTPException(status_code=400, detail="Invalid seller ID")
    
    # Check if buyer is not inquiring to themselves
    if buyer_id == seller_oid:
        raise HTTPException(status_code=400, detail="Cannot send inquiry to yourself")
    
    # SSOT: Convert listingId to ObjectId if provided
    listing_oid = None
    listing = None
    product_name = None
    product_oid = None  # Initialize here - will be set from listing or direct productId
    
    if inquiry.listingId:
        try:
            listing_oid = ObjectId(inquiry.listingId)
            listing = await db.sellerListings.find_one({"_id": listing_oid})
            if listing:
                product_name = listing.get("productName")
                
                # CRITICAL FIX: Get productId from listing for "View Product" link
                listing_product_id = listing.get("productId")
                if listing_product_id:
                    product_oid = listing_product_id if isinstance(listing_product_id, ObjectId) else ObjectId(str(listing_product_id))
                    # Also fetch product name from products collection if not in listing
                    if not product_name:
                        product = await db.products.find_one({"_id": product_oid})
                        if product:
                            product_name = product.get("name")
                
                # Verify listing belongs to seller (compare ObjectIds)
                listing_seller = listing.get("sellerId")
                if isinstance(listing_seller, str):
                    listing_seller = ObjectId(listing_seller)
                if listing_seller != seller_oid:
                    raise HTTPException(status_code=400, detail="Listing does not belong to this seller")
        except Exception as e:
            logger.warning(f"Error processing listingId: {e}")
    
    # SSOT: Convert productId to ObjectId if provided directly (fallback if not from listing)
    if inquiry.productId and not product_oid:
        try:
            product_oid = ObjectId(inquiry.productId)
            product = await db.products.find_one({"_id": product_oid})
            if product:
                product_name = product.get("name")
        except Exception:
            pass
    
    now = datetime.now(timezone.utc)
    
    # Build buyer info (stored but masked until accepted)
    buyer_info = {
        "name": user.get("businessName") or user.get("name") or user.get("email", "").split("@")[0],
        "companyName": user.get("businessName"),
        "email": user.get("email"),
        "phone": user.get("phone"),
        "city": inquiry.locationCity or user.get("city"),
        "state": inquiry.locationState or user.get("state")
    }
    
    # SSOT: All foreign keys stored as ObjectId
    inquiry_doc = {
        "_id": ObjectId(),
        "productId": product_oid,  # ObjectId or None
        "productName": product_name,
        "listingId": listing_oid,  # ObjectId or None
        "sellerId": seller_oid,    # ObjectId
        "buyerId": buyer_id,       # ObjectId
        "quantity": inquiry.quantity,
        "message": inquiry.message,
        "requirementNote": inquiry.message,  # Backward compatibility
        "buyerType": inquiry.buyerType,
        "buyerInfo": buyer_info,
        "status": "pending",  # pending, accepted, rejected, reported
        "createdAt": now,
        "updatedAt": now,
        # Raw material calculation data (if provided)
        "calculationData": inquiry.calculationData
    }
    
    await db.inquiries.insert_one(inquiry_doc)
    
    # Track behavior for ranking boost
    if product_oid and seller_oid:
        try:
            from services.buyer_interaction_service import BuyerInteractionService
            interaction_service = BuyerInteractionService(db)
            await interaction_service.track_inquiry(buyer_id, seller_oid, product_oid)
        except Exception as e:
            logger.warning(f"Failed to track inquiry interaction: {e}")
    
    # ==== SEND EMAIL NOTIFICATIONS ====
    try:
        from services.email_service import get_inquiry_email_service
        email_service = get_inquiry_email_service(db)
        
        # Send buyer confirmation email
        buyer_email = user.get("email")
        buyer_name = user.get("businessName") or user.get("name") or buyer_email.split("@")[0] if buyer_email else "Buyer"
        seller_name = seller.get("businessName") or seller.get("name") or "Seller"
        
        if buyer_email:
            await email_service.send_buyer_inquiry_confirmation(
                to_email=buyer_email,
                buyer_name=buyer_name,
                product_name=product_name or "Product",
                seller_name=seller_name,
                quantity=inquiry.quantity,
                inquiry_id=str(inquiry_doc["_id"])
            )
        
        # Send seller notification email
        seller_email = seller.get("email")
        if seller_email:
            await email_service.send_seller_new_inquiry_notification(
                to_email=seller_email,
                seller_name=seller_name,
                buyer_name=buyer_name,
                buyer_company=user.get("businessName"),
                product_name=product_name or "Product",
                quantity=inquiry.quantity,
                inquiry_id=str(inquiry_doc["_id"]),
                message=inquiry.message
            )
    except Exception as e:
        logger.warning(f"Failed to send inquiry email notifications: {e}")
    
    logger.info(f"Inquiry created: buyer={user.get('email')}, seller={str(seller_oid)}, product={product_name}")
    
    # ===== WhatsApp Extension Layer =====
    # Fetch seller's WhatsApp settings AFTER inquiry is saved (does NOT affect inquiry flow)
    whatsapp_info = None
    try:
        # Check seller's auto-connect setting
        auto_connect = seller.get("whatsappSettings", {}).get("autoWhatsappConnect", True)
        
        if auto_connect:
            # Get primary WhatsApp contact
            primary_contact = await db.sellerWhatsappContacts.find_one({
                "sellerId": seller_oid,
                "isPrimary": True
            })
            
            if primary_contact:
                whatsapp_info = {
                    "enabled": True,
                    "phoneNumber": primary_contact.get("phoneNumber"),
                    "label": primary_contact.get("label"),
                    "sellerName": seller.get("businessName") or seller.get("name") or "Seller"
                }
                
                # Track WhatsApp redirect availability for analytics
                await db.inquiries.update_one(
                    {"_id": inquiry_doc["_id"]},
                    {"$set": {
                        "whatsappAvailable": True,
                        "primaryWhatsappUsed": primary_contact.get("phoneNumber")
                    }}
                )
    except Exception as e:
        logger.warning(f"WhatsApp extension error (non-blocking): {e}")
    
    return {
        "success": True,
        "message": "Inquiry sent successfully",
        "inquiryId": str(inquiry_doc["_id"]),
        "status": "pending",
        "productName": product_name,
        "sellerName": seller.get("businessName") or seller.get("name") or "Seller",
        "whatsapp": whatsapp_info
    }

# NEW: Buyer inquiries endpoint
@api_router.get("/buyer/inquiries")
async def get_buyer_inquiries(
    user: dict = Depends(require_auth),
    status: Optional[str] = Query(None, description="Filter by status: pending, accepted, rejected"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """
    Get all inquiries submitted by the current user (buyer view).
    Shows inquiry status and seller contact if accepted.
    
    SSOT POLICY: Query using ObjectId for foreign keys.
    """
    # SSOT: Convert user._id to ObjectId for query
    buyer_oid = ObjectId(user.get("_id")) if isinstance(user.get("_id"), str) else user.get("_id")
    
    query = {"buyerId": buyer_oid}
    if status:
        query["status"] = status
    
    skip = (page - 1) * limit
    
    inquiries = await db.inquiries.find(query).sort("createdAt", -1).skip(skip).limit(limit).to_list(limit)
    total = await db.inquiries.count_documents(query)
    
    result = []
    for inq in inquiries:
        inq_id = str(inq["_id"])
        
        # Get listing/product info - SSOT: listing_id is now ObjectId
        listing_info = None
        listing_id = inq.get("listingId")
        listing_product_id = None  # To fix missing productId
        
        if listing_id:
            try:
                # Handle both ObjectId and string (for backward compatibility)
                if isinstance(listing_id, str):
                    listing_id = ObjectId(listing_id)
                listing = await db.sellerListings.find_one({"_id": listing_id})
                if listing:
                    listing_info = {
                        "name": listing.get("productName"),
                        "image": listing.get("images", [None])[0] if listing.get("images") else None,
                        "category": listing.get("categoryName")
                    }
                    # CRITICAL FIX: Get productId from listing for "View Product" link
                    listing_product_id = listing.get("productId")
                    if listing_product_id and isinstance(listing_product_id, ObjectId):
                        listing_product_id = str(listing_product_id)
                    elif listing_product_id:
                        listing_product_id = str(listing_product_id)
            except Exception:
                pass
        
        # Get seller info - SSOT: seller_id is now ObjectId
        seller_info = {"businessName": "Seller"}
        seller_id = inq.get("sellerId")
        if seller_id:
            try:
                # Handle both ObjectId and string (for backward compatibility)
                if isinstance(seller_id, str):
                    seller_id = ObjectId(seller_id)
                seller = await db.users.find_one({"_id": seller_id})
                if seller:
                    # Get profile data (may be nested in 'profile' object)
                    profile = seller.get("profile") or {}
                    
                    seller_info = {
                        "businessName": profile.get("businessName") or seller.get("businessName") or "Seller",
                        "city": profile.get("city") or seller.get("city"),
                        "state": profile.get("state") or seller.get("state")
                    }
                    # Include contact info only if inquiry is accepted
                    if inq.get("status") == "accepted":
                        # Phone can be in profile or top-level
                        phone = profile.get("phone") or seller.get("phone")
                        seller_info["phone"] = phone
                        seller_info["email"] = seller.get("email")
                        seller_info["whatsapp"] = phone  # WhatsApp uses same phone
            except Exception as e:
                logger.warning(f"Error fetching seller info: {e}")
        
        # SSOT: Serialize ObjectId fields to string for API response
        # Use productId from inquiry, or fallback to listing's productId
        product_id_val = inq.get("productId")
        if isinstance(product_id_val, ObjectId):
            product_id_val = str(product_id_val)
        
        # CRITICAL FIX: If inquiry has no productId, use listing's productId
        if not product_id_val and listing_product_id:
            product_id_val = listing_product_id
        
        result.append({
            "_id": inq_id,
            "productId": product_id_val,
            "productName": inq.get("productName") or (listing_info.get("name") if listing_info else None),
            "listing": listing_info,
            "seller": seller_info,
            "quantity": inq.get("quantity"),
            "message": inq.get("message") or inq.get("requirementNote"),
            "status": inq.get("status"),
            "sellerResponse": inq.get("sellerResponse") if inq.get("status") == "accepted" else None,
            "createdAt": inq.get("createdAt").isoformat() if inq.get("createdAt") else None,
            "updatedAt": inq.get("updatedAt").isoformat() if inq.get("updatedAt") else None
        })
    
    # DATA INTEGRITY LOG: Verify response structure
    response_data = {
        "inquiries": result,
        "total": total,
        "page": page,
        "pages": (total + limit - 1) // limit if total > 0 else 1
    }
    logger.info(f"[DATA INTEGRITY] /api/buyer/inquiries: buyer_id={str(buyer_oid)}, total={total}, page={page}, pages={response_data['pages']}, result_count={len(result)}")
    
    return response_data

# DEPRECATED: Keep for backward compatibility, redirects to new endpoint
class B2BInquiryCreate(BaseModel):
    """SSOT: All fields use camelCase - DEPRECATED, use InquiryCreate"""
    listingId: str
    quantity: int = Field(..., ge=1)
    requirementNote: Optional[str] = Field(None, max_length=1000)
    buyerType: Literal["trader", "contractor", "oem", "manufacturer", "other"] = "other"
    locationCity: Optional[str] = Field(None, max_length=100)
    locationState: Optional[str] = Field(None, max_length=100)

@api_router.post("/inquiries/b2b")
async def create_b2b_inquiry(
    inquiry: B2BInquiryCreate, 
    user: dict = Depends(require_auth)
):
    """
    DEPRECATED: Use POST /api/inquiries instead.
    Kept for backward compatibility.
    """
    # Get sellerId from listing
    try:
        listing = await db.sellerListings.find_one({"_id": ObjectId(inquiry.listingId)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid listing ID")
    
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    
    if listing.get("status") != "active":
        raise HTTPException(status_code=400, detail="Listing is not available for inquiries")
    
    # SSOT: Use camelCase field names (sellerId, productId)
    seller_oid = listing.get("sellerId")
    product_oid = listing.get("productId")
    
    # Forward to new endpoint logic
    new_inquiry = InquiryCreate(
        productId=str(product_oid) if product_oid else None,
        sellerId=str(seller_oid) if seller_oid else None,
        listingId=inquiry.listingId,
        quantity=inquiry.quantity,
        message=inquiry.requirementNote,
        buyerType=inquiry.buyerType,
        locationCity=inquiry.locationCity,
        locationState=inquiry.locationState
    )
    
    return await create_inquiry(new_inquiry, user)

# DEPRECATED: Keep for backward compatibility
@api_router.get("/inquiries/b2b/my")
async def get_my_b2b_inquiries(
    user: dict = Depends(require_auth),
    status: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """
    DEPRECATED: Use GET /api/buyer/inquiries instead.
    Kept for backward compatibility.
    """
    return await get_buyer_inquiries(user, status, page, limit)

# ============== NOTIFICATION ENDPOINTS ==============

@api_router.get("/notifications")
async def get_notifications(user: dict = Depends(require_auth)):
    """Get user notifications"""
    notifications = await db.notifications.find({
        "user_id": ObjectId(user["_id"]),
        "status": "pending"
    }).sort("createdAt", -1).to_list(50)
    
    return serialize_doc(notifications)

@api_router.put("/notifications/{notification_id}/read")
async def mark_notification_read(notification_id: str, user: dict = Depends(require_auth)):
    """Mark notification as read"""
    await db.notifications.update_one(
        {"_id": ObjectId(notification_id), "user_id": ObjectId(user["_id"])},
        {"$set": {"status": "read"}}
    )
    return {"message": "Notification marked as read"}

# ============== SUBSCRIPTION ENDPOINTS ==============

@api_router.get("/subscription")
async def get_subscription(user: dict = Depends(require_auth)):
    """Get current subscription status"""
    return user.get("subscription", {})

@api_router.post("/subscription/subscribe")
async def subscribe(user: dict = Depends(require_auth)):
    """Subscribe to premium (placeholder for payment integration)"""
    # This would integrate with a payment gateway
    await db.users.update_one(
        {"_id": ObjectId(user["_id"])},
        {"$set": {
            "subscription.status": "active",
            "subscription.subscribed_at": datetime.now(timezone.utc),
            "subscription.expires_at": datetime.now(timezone.utc) + timedelta(days=90),
            "subscription.enquiriesThisMonth": 0
        }}
    )
    return {"message": "Subscription activated for 90 days"}

# ============== SEED DATA ENDPOINT ==============

@api_router.post("/admin/seed")
async def seed_data(admin: dict = Depends(require_admin)):
    """Seed initial categories and products (admin only) - Legacy endpoint"""
    # Check if already seeded
    existing = await db.categories.count_documents({})
    if existing > 0:
        return {"message": "Data already seeded"}
    
    # Redirect to new seed endpoint
    return await seed_industrial_catalog_internal()

@api_router.post("/admin/seed-v2")
async def seed_industrial_catalog(admin: dict = Depends(require_admin)):
    """
    Seed industrial product catalog with:
    - Categories
    - Product Families
    - Product Variants
    - Locked Technical Specifications
    """
    return await seed_industrial_catalog_internal()

async def seed_industrial_catalog_internal():
    """
    Seed industrial product catalog with:
    - Categories
    - Product Families
    - Product Variants
    - Locked Technical Specifications
    """
    # Clear existing data for fresh seed
    await db.categories.delete_many({})
    await db.products.delete_many({})
    
    # Industrial Categories with full hierarchy
    catalog = [
        {
            "name": "Electrical Equipment",
            "description": "Motors, transformers, switchgear, and electrical machinery",
            "icon": "flash-outline",
            "families": [
                {
                    "family": "Electric Motor",
                    "variants": [
                        {
                            "variant": "AC Motor",
                            "name": "Three Phase AC Motor",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Phase", "key": "phase", "type": "dropdown", "options": ["Single Phase", "Three Phase"], "required": True},
                                {"name": "Voltage", "key": "voltage", "type": "dropdown", "options": ["220V", "380V", "415V", "440V"], "unit": "V", "required": True},
                                {"name": "Frequency", "key": "frequency", "type": "dropdown", "options": ["50 Hz", "60 Hz"], "required": True},
                                {"name": "Power Rating", "key": "power_rating", "type": "dropdown", "options": ["0.5 HP", "1 HP", "2 HP", "3 HP", "5 HP", "7.5 HP", "10 HP", "15 HP", "20 HP", "25 HP", "30 HP", "40 HP", "50 HP"], "required": True},
                                {"name": "Efficiency Class", "key": "efficiency_class", "type": "dropdown", "options": ["IE1", "IE2", "IE3", "IE4"], "required": False},
                                {"name": "Mounting Type", "key": "mounting_type", "type": "dropdown", "options": ["Foot Mounted", "Flange Mounted", "Foot + Flange"], "required": True},
                                {"name": "RPM", "key": "rpm", "type": "dropdown", "options": ["750", "1000", "1500", "3000"], "required": True}
                            ]
                        },
                        {
                            "variant": "DC Motor",
                            "name": "Brushless DC Motor",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Voltage", "key": "voltage", "type": "dropdown", "options": ["12V", "24V", "48V", "72V", "110V"], "unit": "V", "required": True},
                                {"name": "Power Rating", "key": "power_rating", "type": "dropdown", "options": ["0.25 HP", "0.5 HP", "1 HP", "2 HP", "3 HP", "5 HP"], "required": True},
                                {"name": "Motor Type", "key": "motor_type", "type": "dropdown", "options": ["Brushed", "Brushless"], "required": True},
                                {"name": "RPM", "key": "rpm", "type": "dropdown", "options": ["1000", "1500", "2000", "3000", "4000"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "Power Cable",
                    "variants": [
                        {
                            "variant": "Copper Cable",
                            "name": "Armoured Copper Cable",
                            "unit": "meters",
                            "specSchema": [
                                {"name": "Core Size", "key": "core_size", "type": "dropdown", "options": ["1.5 sq mm", "2.5 sq mm", "4 sq mm", "6 sq mm", "10 sq mm", "16 sq mm", "25 sq mm", "35 sq mm", "50 sq mm", "70 sq mm", "95 sq mm"], "required": True},
                                {"name": "Number of Cores", "key": "cores", "type": "dropdown", "options": ["1 Core", "2 Core", "3 Core", "3.5 Core", "4 Core"], "required": True},
                                {"name": "Voltage Grade", "key": "voltage_grade", "type": "dropdown", "options": ["650V", "1.1kV", "3.3kV", "6.6kV", "11kV"], "required": True},
                                {"name": "Armour Type", "key": "armour", "type": "dropdown", "options": ["Unarmoured", "Steel Wire Armoured", "Steel Tape Armoured"], "required": True},
                                {"name": "Insulation", "key": "insulation", "type": "dropdown", "options": ["PVC", "XLPE", "Rubber"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "Switchgear",
                    "variants": [
                        {
                            "variant": "MCB",
                            "name": "Miniature Circuit Breaker",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Poles", "key": "poles", "type": "dropdown", "options": ["Single Pole", "Double Pole", "Triple Pole", "Four Pole"], "required": True},
                                {"name": "Current Rating", "key": "current_rating", "type": "dropdown", "options": ["6A", "10A", "16A", "20A", "25A", "32A", "40A", "50A", "63A"], "required": True},
                                {"name": "Breaking Capacity", "key": "breaking_capacity", "type": "dropdown", "options": ["6kA", "10kA", "15kA"], "required": True},
                                {"name": "Curve Type", "key": "curve_type", "type": "dropdown", "options": ["B Curve", "C Curve", "D Curve"], "required": True}
                            ]
                        },
                        {
                            "variant": "MCCB",
                            "name": "Moulded Case Circuit Breaker",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Frame Size", "key": "frame_size", "type": "dropdown", "options": ["100A Frame", "160A Frame", "250A Frame", "400A Frame", "630A Frame", "800A Frame"], "required": True},
                                {"name": "Current Rating", "key": "current_rating", "type": "dropdown", "options": ["16A", "25A", "32A", "40A", "50A", "63A", "80A", "100A", "125A", "160A", "200A", "250A", "320A", "400A"], "required": True},
                                {"name": "Breaking Capacity", "key": "breaking_capacity", "type": "dropdown", "options": ["25kA", "36kA", "50kA", "70kA"], "required": True},
                                {"name": "Trip Unit", "key": "trip_unit", "type": "dropdown", "options": ["Thermal Magnetic", "Electronic"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        },
        {
            "name": "Steel & Metals",
            "description": "Steel products, metal sheets, pipes, and raw materials",
            "icon": "cube-outline",
            "families": [
                {
                    "family": "TMT Bars",
                    "variants": [
                        {
                            "variant": "Fe-500D TMT",
                            "name": "Fe-500D Grade TMT Bars",
                            "unit": "tons",
                            "specSchema": [
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["Fe-415", "Fe-500", "Fe-500D", "Fe-550", "Fe-550D", "Fe-600"], "required": True},
                                {"name": "Diameter", "key": "diameter", "type": "dropdown", "options": ["8mm", "10mm", "12mm", "16mm", "20mm", "25mm", "32mm"], "required": True},
                                {"name": "Length", "key": "length", "type": "dropdown", "options": ["12m Standard", "Custom Cut"], "required": True},
                                {"name": "Standard", "key": "standard", "type": "dropdown", "options": ["IS 1786", "ASTM A615"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "MS Plates",
                    "variants": [
                        {
                            "variant": "Hot Rolled MS Plate",
                            "name": "Hot Rolled Mild Steel Plate",
                            "unit": "kg",
                            "specSchema": [
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["IS 2062 E250", "IS 2062 E350", "ASTM A36", "S275JR", "S355JR"], "required": True},
                                {"name": "Thickness", "key": "thickness", "type": "dropdown", "options": ["3mm", "4mm", "5mm", "6mm", "8mm", "10mm", "12mm", "16mm", "20mm", "25mm"], "required": True},
                                {"name": "Width", "key": "width", "type": "dropdown", "options": ["1250mm", "1500mm", "1800mm", "2000mm"], "required": True},
                                {"name": "Length", "key": "length", "type": "dropdown", "options": ["2500mm", "3000mm", "6000mm", "Custom"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "MS Pipes",
                    "variants": [
                        {
                            "variant": "ERW MS Pipe",
                            "name": "Electric Resistance Welded MS Pipe",
                            "unit": "meters",
                            "specSchema": [
                                {"name": "Outer Diameter", "key": "od", "type": "dropdown", "options": ["15mm", "20mm", "25mm", "32mm", "40mm", "50mm", "65mm", "80mm", "100mm", "150mm"], "required": True},
                                {"name": "Thickness", "key": "thickness", "type": "dropdown", "options": ["1.6mm", "2mm", "2.5mm", "3mm", "3.5mm", "4mm", "5mm", "6mm"], "required": True},
                                {"name": "Length", "key": "length", "type": "dropdown", "options": ["6m Standard", "Custom Length"], "required": True},
                                {"name": "Standard", "key": "standard", "type": "dropdown", "options": ["IS 1239", "IS 3589", "ASTM A53"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "Stainless Steel",
                    "variants": [
                        {
                            "variant": "SS Sheet",
                            "name": "Stainless Steel Sheet",
                            "unit": "kg",
                            "specSchema": [
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["SS 304", "SS 304L", "SS 316", "SS 316L", "SS 202", "SS 430"], "required": True},
                                {"name": "Thickness", "key": "thickness", "type": "dropdown", "options": ["0.5mm", "0.8mm", "1mm", "1.2mm", "1.5mm", "2mm", "3mm", "4mm", "5mm", "6mm"], "required": True},
                                {"name": "Finish", "key": "finish", "type": "dropdown", "options": ["No.1", "2B", "BA", "No.4", "Mirror", "Hairline"], "required": True},
                                {"name": "Width", "key": "width", "type": "dropdown", "options": ["1000mm", "1220mm", "1250mm", "1500mm"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        },
        {
            "name": "Industrial Chemicals",
            "description": "Solvents, acids, and industrial chemicals",
            "icon": "flask-outline",
            "families": [
                {
                    "family": "Caustic Soda",
                    "variants": [
                        {
                            "variant": "Caustic Soda Flakes",
                            "name": "Sodium Hydroxide Flakes",
                            "unit": "kg",
                            "specSchema": [
                                {"name": "Purity", "key": "purity", "type": "dropdown", "options": ["96%", "98%", "99%"], "required": True},
                                {"name": "Form", "key": "form", "type": "dropdown", "options": ["Flakes", "Pearls", "Lye (Solution)"], "required": True},
                                {"name": "Packaging", "key": "packaging", "type": "dropdown", "options": ["25 kg Bag", "50 kg Bag", "Drum", "Tanker"], "required": True},
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["Technical Grade", "Food Grade", "Pharma Grade"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "Sulphuric Acid",
                    "variants": [
                        {
                            "variant": "Commercial Sulphuric Acid",
                            "name": "Sulphuric Acid H2SO4",
                            "unit": "liters",
                            "specSchema": [
                                {"name": "Concentration", "key": "concentration", "type": "dropdown", "options": ["50%", "70%", "98%", "99%"], "required": True},
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["Commercial", "CP Grade", "AR Grade", "Battery Grade"], "required": True},
                                {"name": "Packaging", "key": "packaging", "type": "dropdown", "options": ["Carboy", "Drum", "IBC", "Tanker"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        },
        {
            "name": "Building Materials",
            "description": "Cement, bricks, sand, and construction materials",
            "icon": "business-outline",
            "families": [
                {
                    "family": "Cement",
                    "variants": [
                        {
                            "variant": "OPC Cement",
                            "name": "Ordinary Portland Cement",
                            "unit": "bags",
                            "specSchema": [
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["OPC 33", "OPC 43", "OPC 53"], "required": True},
                                {"name": "Brand", "key": "brand", "type": "dropdown", "options": ["UltraTech", "ACC", "Ambuja", "Shree", "Dalmia", "JK Cement", "Birla", "Other"], "required": True},
                                {"name": "Bag Size", "key": "bag_size", "type": "dropdown", "options": ["50 kg"], "required": True},
                                {"name": "Standard", "key": "standard", "type": "dropdown", "options": ["IS 269", "IS 8112", "IS 12269"], "required": True}
                            ]
                        },
                        {
                            "variant": "PPC Cement",
                            "name": "Portland Pozzolana Cement",
                            "unit": "bags",
                            "specSchema": [
                                {"name": "Type", "key": "type", "type": "dropdown", "options": ["Fly Ash Based", "Calcined Clay Based"], "required": True},
                                {"name": "Brand", "key": "brand", "type": "dropdown", "options": ["UltraTech", "ACC", "Ambuja", "Shree", "Dalmia", "JK Cement", "Birla", "Other"], "required": True},
                                {"name": "Bag Size", "key": "bag_size", "type": "dropdown", "options": ["50 kg"], "required": True},
                                {"name": "Standard", "key": "standard", "type": "dropdown", "options": ["IS 1489 Part 1", "IS 1489 Part 2"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "Ready Mix Concrete",
                    "variants": [
                        {
                            "variant": "Standard RMC",
                            "name": "Ready Mix Concrete",
                            "unit": "cubic meters",
                            "specSchema": [
                                {"name": "Grade", "key": "grade", "type": "dropdown", "options": ["M10", "M15", "M20", "M25", "M30", "M35", "M40", "M45", "M50"], "required": True},
                                {"name": "Slump", "key": "slump", "type": "dropdown", "options": ["25-50mm", "50-75mm", "75-100mm", "100-150mm", "150-200mm"], "required": True},
                                {"name": "Max Aggregate Size", "key": "aggregate_size", "type": "dropdown", "options": ["10mm", "20mm", "40mm"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        },
        {
            "name": "Bearings & Transmission",
            "description": "Ball bearings, roller bearings, belts, and power transmission",
            "icon": "settings-outline",
            "families": [
                {
                    "family": "Ball Bearings",
                    "variants": [
                        {
                            "variant": "Deep Groove Ball Bearing",
                            "name": "DGBB Ball Bearing",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Bore Diameter", "key": "bore_dia", "type": "dropdown", "options": ["10mm", "12mm", "15mm", "17mm", "20mm", "25mm", "30mm", "35mm", "40mm", "50mm", "60mm", "70mm", "80mm"], "required": True},
                                {"name": "Series", "key": "series", "type": "dropdown", "options": ["6000", "6200", "6300", "6400"], "required": True},
                                {"name": "Shield Type", "key": "shield", "type": "dropdown", "options": ["Open", "ZZ (Metal Shield)", "2RS (Rubber Seal)"], "required": True},
                                {"name": "Brand", "key": "brand", "type": "dropdown", "options": ["SKF", "FAG", "NSK", "NTN", "Timken", "NBC", "ZKL", "Other"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "V-Belts",
                    "variants": [
                        {
                            "variant": "Classical V-Belt",
                            "name": "Classical Section V-Belt",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Section", "key": "section", "type": "dropdown", "options": ["A Section", "B Section", "C Section", "D Section", "E Section"], "required": True},
                                {"name": "Length", "key": "length", "type": "dropdown", "options": ["20\"", "25\"", "30\"", "35\"", "40\"", "45\"", "50\"", "55\"", "60\"", "70\"", "80\"", "90\"", "100\"", "Custom"], "required": True},
                                {"name": "Brand", "key": "brand", "type": "dropdown", "options": ["Fenner", "Gates", "Optibelt", "PIX", "Continental", "Other"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        },
        {
            "name": "Safety & PPE",
            "description": "Personal protective equipment and safety gear",
            "icon": "shield-outline",
            "families": [
                {
                    "family": "Safety Helmets",
                    "variants": [
                        {
                            "variant": "Industrial Safety Helmet",
                            "name": "Hard Hat Safety Helmet",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Type", "key": "type", "type": "dropdown", "options": ["Type I (Top Impact)", "Type II (Top + Side Impact)"], "required": True},
                                {"name": "Shell Material", "key": "material", "type": "dropdown", "options": ["HDPE", "ABS", "Fiberglass"], "required": True},
                                {"name": "Suspension", "key": "suspension", "type": "dropdown", "options": ["Ratchet", "Pin Lock", "Push Key"], "required": True},
                                {"name": "Standard", "key": "standard", "type": "dropdown", "options": ["IS 2925", "ANSI Z89.1", "EN 397"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "Safety Shoes",
                    "variants": [
                        {
                            "variant": "Steel Toe Safety Shoe",
                            "name": "Steel Toe Industrial Safety Shoe",
                            "unit": "pairs",
                            "specSchema": [
                                {"name": "Size Range", "key": "size", "type": "dropdown", "options": ["6", "7", "8", "9", "10", "11", "12"], "required": True},
                                {"name": "Toe Cap", "key": "toe_cap", "type": "dropdown", "options": ["Steel Toe", "Composite Toe", "Aluminum Toe"], "required": True},
                                {"name": "Sole Type", "key": "sole", "type": "dropdown", "options": ["PU Sole", "Rubber Sole", "PU/Rubber Double Density"], "required": True},
                                {"name": "Standard", "key": "standard", "type": "dropdown", "options": ["IS 15298", "EN ISO 20345", "ASTM F2413"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        },
        {
            "name": "Packaging Materials",
            "description": "Boxes, tapes, films, and packaging supplies",
            "icon": "cube-outline",
            "families": [
                {
                    "family": "Corrugated Boxes",
                    "variants": [
                        {
                            "variant": "3-Ply Corrugated Box",
                            "name": "3-Ply Corrugated Carton",
                            "unit": "pieces",
                            "specSchema": [
                                {"name": "Ply", "key": "ply", "type": "dropdown", "options": ["3 Ply", "5 Ply", "7 Ply"], "required": True},
                                {"name": "Flute Type", "key": "flute", "type": "dropdown", "options": ["A Flute", "B Flute", "C Flute", "E Flute", "BC Flute"], "required": True},
                                {"name": "GSM", "key": "gsm", "type": "dropdown", "options": ["100 GSM", "120 GSM", "150 GSM", "180 GSM", "200 GSM"], "required": True},
                                {"name": "Box Type", "key": "box_type", "type": "dropdown", "options": ["Regular Slotted", "Half Slotted", "Die Cut", "Custom"], "required": True}
                            ]
                        }
                    ]
                },
                {
                    "family": "BOPP Tape",
                    "variants": [
                        {
                            "variant": "Brown BOPP Tape",
                            "name": "Brown Packing Tape",
                            "unit": "rolls",
                            "specSchema": [
                                {"name": "Width", "key": "width", "type": "dropdown", "options": ["24mm", "36mm", "48mm", "72mm"], "required": True},
                                {"name": "Length", "key": "length", "type": "dropdown", "options": ["40m", "65m", "100m", "200m"], "required": True},
                                {"name": "Micron", "key": "micron", "type": "dropdown", "options": ["38 micron", "40 micron", "45 micron", "48 micron"], "required": True},
                                {"name": "Color", "key": "color", "type": "dropdown", "options": ["Brown", "Transparent", "White", "Custom Print"], "required": True}
                            ]
                        }
                    ]
                }
            ]
        }
    ]
    
    # Insert data
    for cat_data in catalog:
        cat_doc = {
            "_id": ObjectId(),
            "name": cat_data["name"],
            "description": cat_data["description"],
            "icon": cat_data["icon"],
            "createdAt": datetime.now(timezone.utc),
            "active": True
        }
        await db.categories.insert_one(cat_doc)
        
        for family_data in cat_data.get("families", []):
            for variant_data in family_data.get("variants", []):
                prod_doc = {
                    "_id": ObjectId(),
                    "category_id": cat_doc["_id"],
                    "family": family_data["family"],
                    "variant": variant_data["variant"],
                    "name": variant_data["name"],
                    "description": f"{variant_data['name']} - Industrial Grade",
                    "unit": variant_data["unit"],
                    "standardParameters": [spec["key"] for spec in variant_data.get("specSchema", [])],
                    "specSchema": variant_data.get("specSchema", []),
                    "createdAt": datetime.now(timezone.utc),
                    "active": True
                }
                await db.products.insert_one(prod_doc)
    
    # Count inserted
    cat_count = await db.categories.count_documents({})
    prod_count = await db.products.count_documents({})
    
    return {
        "message": "Industrial catalog seeded successfully",
        "categories": cat_count,
        "products": prod_count
    }

# ============== ADMIN MANAGEMENT ENDPOINTS ==============

# === Admin Pydantic Models ===

class AdminCategoryCreate(BaseModel):
    """
    Create a new category (admin only).
    SSOT: All fields use camelCase to match database schema.
    """
    name: str = Field(..., min_length=2, max_length=100, description="Category name")
    description: Optional[str] = Field(None, max_length=500, description="Category description")
    imageUrl: Optional[str] = Field(None, description="Category image URL (Firebase URL)")
    displayOrder: Optional[int] = Field(0, ge=0, description="Display order for sorting")

class AdminCategoryUpdate(BaseModel):
    """
    Update a category (admin only).
    SSOT: All fields use camelCase to match database schema.
    """
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    description: Optional[str] = Field(None, max_length=500)
    imageUrl: Optional[str] = Field(None, description="Category image URL (Firebase URL)")
    displayOrder: Optional[int] = Field(None, ge=0)
    isActive: Optional[bool] = None
    categoryType: Optional[str] = Field(None, pattern="^(standard|raw_material)$", description="Category type: standard or raw_material")

class SpecField(BaseModel):
    """
    Specification field definition for templates.
    SSOT: All fields use camelCase to match database schema.
    """
    key: str = Field(..., description="Unique field key (e.g., 'power', 'voltage')")
    label: str = Field(..., description="Display label")
    fieldType: str = Field(..., description="Field type: text, number, dropdown, boolean")
    unit: Optional[str] = Field(None, description="Unit of measurement (kg, mm, volt)")
    options: Optional[List[str]] = Field(None, description="Options for dropdown type")
    required: bool = Field(False, description="Whether field is required")
    displayOrder: int = Field(0, ge=0, description="Display order")


class AdminSpecTemplateCreate(BaseModel):
    """
    Create a specification template (admin only).
    SSOT: All fields use camelCase to match database schema.
    
    For raw material templates:
    - Set templateType to 'raw_material'
    - Set formulaType to calculation formula (round_bar, square_bar, pipe, plate, sheet)
    - Set supportedShapes to list of shapes the template supports
    """
    name: str = Field(..., min_length=2, max_length=100)
    categoryId: str = Field(..., description="Category ID (ObjectId string)")
    fields: List[SpecField]
    # Raw material template fields
    templateType: Optional[str] = Field(default="standard", pattern="^(standard|raw_material)$", description="Template type: standard or raw_material")
    formulaType: Optional[str] = Field(default=None, pattern="^(round_bar|square_bar|pipe|plate|sheet)$", description="Formula type for weight calculation")
    supportedShapes: Optional[List[str]] = Field(default=None, description="List of supported shapes for raw material templates")

class AdminSpecTemplateUpdate(BaseModel):
    """
    Update a specification template (admin only).
    SSOT: All fields use camelCase to match database schema.
    """
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    fields: Optional[List[SpecField]] = None
    isActive: Optional[bool] = None
    # Raw material template fields
    templateType: Optional[str] = Field(default=None, pattern="^(standard|raw_material)$", description="Template type: standard or raw_material")
    formulaType: Optional[str] = Field(default=None, pattern="^(round_bar|square_bar|pipe|plate|sheet)$", description="Formula type for weight calculation")
    supportedShapes: Optional[List[str]] = Field(default=None, description="List of supported shapes for raw material templates")

class AdminProductCreate(BaseModel):
    """
    Admin creates products as structural definitions (templates) only.
    Products define WHAT can be sold, not WHO sells it or for HOW MUCH.
    
    ARCHITECTURAL RULE:
    - Admin creates product TEMPLATE with: name, categoryId, coverImageUrl, description
    - Seller creates LISTING with: productId, sellerId, images, price (pricing.slabs)
    - Price belongs to SELLER, NOT to PRODUCT
    
    SSOT: All fields use camelCase to match database schema.
    
    SYSTEM FIELDS (generated by backend, NOT accepted from frontend):
    - isActive, createdAt, updatedAt, createdBy, categoryName
    """
    # Required user-provided fields
    name: str = Field(..., min_length=2, max_length=200, description="Product name")
    categoryId: str = Field(..., description="Category ID (ObjectId string)")
    
    # Product type - determines how the product page renders
    product_type: str = Field(default="standard_product", description="Product type: 'raw_material' or 'standard_product'")
    
    # Optional user-provided fields
    coverImageUrl: Optional[str] = Field(None, description="Product cover image URL (Cloudinary URL)")
    description: Optional[str] = Field(None, max_length=2000, description="Product description")
    specTemplateIds: List[str] = Field(default_factory=list, description="IDs of spec templates for this product")
    family: Optional[str] = Field(None, max_length=100)
    variant: Optional[str] = Field(None, max_length=100)
    unit: Optional[str] = Field(None, max_length=20, description="Unit of measurement")
    
    @field_validator('product_type')
    @classmethod
    def validate_product_type(cls, v):
        allowed = ['raw_material', 'standard_product']
        if v not in allowed:
            raise ValueError(f"product_type must be one of: {allowed}")
        return v
    
    @field_validator('coverImageUrl')
    @classmethod
    def validate_cloudinary_url(cls, v):
        if v is None or v == '':
            return None
        # Validate Cloudinary URL format
        CLOUDINARY_CLOUD_NAME = 'dco24qmoq'
        valid_prefix = f'https://res.cloudinary.com/{CLOUDINARY_CLOUD_NAME}/'
        if not v.startswith(valid_prefix):
            raise ValueError(f'Invalid image URL. Must be from Cloudinary (start with {valid_prefix})')
        return v

class AdminProductUpdate(BaseModel):
    """Update a product definition (admin only) - SSOT: camelCase"""
    name: Optional[str] = Field(None, min_length=2, max_length=200)
    description: Optional[str] = None
    specTemplateIds: Optional[List[str]] = None
    family: Optional[str] = None
    variant: Optional[str] = None
    coverImageUrl: Optional[str] = None
    unit: Optional[str] = None
    isActive: Optional[bool] = None
    product_type: Optional[str] = Field(None, description="Product type: 'raw_material' or 'standard_product'")
    
    @field_validator('product_type')
    @classmethod
    def validate_product_type(cls, v):
        if v is None:
            return v
        allowed = ['raw_material', 'standard_product']
        if v not in allowed:
            raise ValueError(f"product_type must be one of: {allowed}")
        return v
    
    @field_validator('coverImageUrl')
    @classmethod
    def validate_cloudinary_url(cls, v):
        if v is None or v == '':
            return None
        # Validate Cloudinary URL format
        CLOUDINARY_CLOUD_NAME = 'dco24qmoq'
        valid_prefix = f'https://res.cloudinary.com/{CLOUDINARY_CLOUD_NAME}/'
        if not v.startswith(valid_prefix):
            raise ValueError(f'Invalid image URL. Must be from Cloudinary (start with {valid_prefix})')
        return v

# === Category Admin Endpoints ===

@api_router.get("/admin/categories")
async def admin_list_categories(
    admin: dict = Depends(require_admin),
    include_inactive: bool = Query(False)
):
    """List all categories (admin only)"""
    query = {} if include_inactive else {"isActive": {"$ne": False}}  # SSOT: camelCase
    categories = await db.categories.find(query).sort("display_order", 1).to_list(length=100)
    
    # Safe serialization and add counts
    serialized_categories = []
    for cat in categories:
        serialized = serialize_mongo_doc(cat)
        # SSOT: Query with both categoryId (ObjectId) and category_id (string) for backward compatibility
        cat_oid = cat["_id"]
        cat_str = str(cat["_id"])
        serialized["productCount"] = await db.products.count_documents({
            "$or": [
                {"categoryId": cat_oid},
                {"category_id": cat_str}
            ]
        })
        # SSOT: Use seller_listings collection
        serialized["listingCount"] = await db.sellerListings.count_documents({"status": {"$in": ["active", "paused", "draft"]}})
        serialized_categories.append(serialized)
    
    return {"categories": serialized_categories, "total": len(serialized_categories)}

def _category_slugify(name: str) -> str:
    """Batch 6: canonical category slug from name (same rules as V4/V20)."""
    slug = (name or "").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = re.sub(r"-+", "-", slug)
    return slug.strip("-")


async def _generate_unique_category_slug(
    base_name: str, doc_id: ObjectId, exclude_id: Optional[ObjectId] = None
) -> str:
    """Deterministic uniqueness: slugify(name), then -2, -3, ... on collision.

    Batch 6 final remediation:
    - Correction 1: the empty/ObjectId-like fallback is derived from the
      category's own ObjectId ("category-<last 8 hex>"), not a random UUID,
      so slug generation is deterministic and reproducible.
    - Correction 2: `exclude_id` excludes the category being renamed from
      the collision check, so a rename whose name slugifies to the
      category's own current slug is not falsely treated as a collision.
    - Never produces an ObjectId-like slug (24 hex chars): the "category-"
      prefix guarantees it, so /categories/{slug} cannot be ambiguous with
      legacy /categories/{ObjectId} addresses.
    """
    base = _category_slugify(base_name)
    if not base or re.fullmatch(r"[0-9a-f]{24}", base):
        base = f"category-{str(doc_id)[-8:]}"
    candidate = base
    counter = 2
    collision_query = {"slug": candidate}
    if exclude_id is not None:
        collision_query["_id"] = {"$ne": exclude_id}
    while await db.categories.find_one(collision_query, {"_id": 1}):
        candidate = f"{base}-{counter}"
        counter += 1
        collision_query["slug"] = candidate
    return candidate


@api_router.post("/admin/categories")
async def admin_create_category(
    category: AdminCategoryCreate,
    admin: dict = Depends(require_admin)
):
    """Create a new category (admin only) - SSOT: camelCase"""
    # Check for duplicate name
    existing = await db.categories.find_one({"name": {"$regex": f"^{category.name}$", "$options": "i"}})
    if existing:
        raise HTTPException(status_code=400, detail="Category with this name already exists")
    
    now = datetime.now(timezone.utc)
    # Batch 6: assign a unique canonical slug at creation time so the category
    # is immediately addressable at /categories/{slug}.
    # Batch 6 final remediation: the document _id is generated first so the
    # slug fallback (if ever needed) is deterministic and ID-based.
    category_oid = ObjectId()
    assigned_slug = await _generate_unique_category_slug(category.name, category_oid)
    category_doc = {
        "_id": category_oid,
        "name": category.name,
        "slug": assigned_slug,
        "description": category.description,
        "imageUrl": category.imageUrl,  # SSOT: camelCase - Firebase URL
        "displayOrder": category.displayOrder or 0,  # SSOT: camelCase
        "isActive": True,
        # Decision 2 (creation-time invariant): every category is born versioned.
        # The category-version publication gate fails closed on a missing version,
        # so a category created without one would hide every product in it. A new
        # category has no reliable prior version, so 1 is its starting point; only
        # a relevant category change (services.seo_category_events) moves it on.
        # This does NOT approve any product: approval stays with SEO validation.
        "seoVersion": 1,
        "createdAt": now,
        "createdBy": admin["_id"],  # ObjectId
        "updatedAt": now
    }
    
    # Batch 6 final remediation (correction 3): a concurrent create can claim
    # the same slug between the uniqueness probe and this write, and the
    # unique sparse slug index then rejects the insert. Retry once with a
    # freshly derived deterministic slug; answer 409 if that is taken too.
    try:
        await db.categories.insert_one(category_doc)
    except DuplicateKeyError:
        category_doc["_id"] = ObjectId()
        category_doc["slug"] = await _generate_unique_category_slug(
            category.name, category_doc["_id"]
        )
        try:
            await db.categories.insert_one(category_doc)
        except DuplicateKeyError:
            raise HTTPException(status_code=409, detail="Category slug conflict; please retry")
    
    # Safe serialization
    serialized = serialize_mongo_doc(category_doc)
    
    logger.info(f"Admin {admin['email']} created category: {category.name}")
    return {"message": "Category created successfully", "category": serialized}

@api_router.patch("/admin/categories/{category_id}")
async def admin_update_category(
    category_id: str,
    updates: AdminCategoryUpdate,
    admin: dict = Depends(require_admin)
):
    """Update a category (admin only) - SSOT: camelCase"""
    existing = await db.categories.find_one({"_id": ObjectId(category_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Category not found")
    
    update_data = {"updatedAt": datetime.now(timezone.utc)}  # SSOT: camelCase
    renamed_from_slug = None  # Batch 6: set when a rename moves the canonical slug
    
    if updates.name is not None and updates.name != existing.get("name"):
        # Check for duplicate name
        dup = await db.categories.find_one({
            "_id": {"$ne": ObjectId(category_id)},
            "name": {"$regex": f"^{re.escape(updates.name)}$", "$options": "i"}
        })
        if dup:
            raise HTTPException(status_code=400, detail="Category with this name already exists")
        update_data["name"] = updates.name
        # Batch 6 (owner revision 4): rename preserves the old slug as an
        # explicit legacy mapping and moves the canonical slug to the new
        # name-derived slug, so old /categories/{old-slug} URLs redirect to
        # the current canonical address (never orphaned).
        renamed_from_slug = existing.get("slug")
        # Batch 6 final remediation (correction 2): the collision check must
        # exclude the category being renamed, so a rename whose name slugifies
        # to the category's own current slug keeps that slug instead of
        # spuriously moving to a "-2" variant.
        new_slug = await _generate_unique_category_slug(
            updates.name, ObjectId(category_id), exclude_id=ObjectId(category_id)
        )
        update_data["slug"] = new_slug
    
    if updates.description is not None:
        update_data["description"] = updates.description
    if updates.imageUrl is not None:
        update_data["imageUrl"] = updates.imageUrl  # SSOT: camelCase - Firebase URL
    if updates.displayOrder is not None:
        update_data["displayOrder"] = updates.displayOrder  # SSOT: camelCase
    if updates.categoryType is not None:
        update_data["categoryType"] = updates.categoryType  # standard or raw_material
    
    # Batch 6 final remediation (correction 3): the rename write can still hit
    # the unique slug index if a concurrent request claimed the derived slug
    # between the pre-check and this update — answer 409 instead of an
    # unhandled 500. The legacy mapping is only recorded after the rename
    # itself succeeded, so a failed rename leaves no partial legacySlugs state.
    # Batch 6 final review (correction 5): the canonical slug change and the
    # legacy slug preservation are ONE atomic MongoDB update — $set and
    # $addToSet are composed into a single update document, applied together
    # or not at all, so no partial rename state (new slug without its legacy
    # mapping, or the reverse) can ever be observed. Conflict handling is
    # unchanged: a concurrent write that claims the derived slug first still
    # fails the unique slug index and answers 409.
    rename_add_to_set = None
    if renamed_from_slug and renamed_from_slug != update_data.get("slug"):
        rename_add_to_set = {"legacySlugs": renamed_from_slug}
    # Event-first category change (services/seo_category_events) ONLY for SEO-relevant
    # changes. A rename changes the SEO text and source fingerprint; other fields do not.
    from services.seo_category_events import apply_category_change, CategoryVersionConflict
    if "name" in update_data:
        change = dict(update_data)
        try:
            await apply_category_change(db, ObjectId(category_id), change, rename_add_to_set)
        except CategoryVersionConflict:
            raise HTTPException(status_code=409, detail="Category changed concurrently; please retry")
    else:
        try:
            await db.categories.update_one({"_id": ObjectId(category_id)}, {"$set": update_data})
        except DuplicateKeyError:
            raise HTTPException(status_code=409, detail="Category slug conflict; please retry")
    
    updated = await db.categories.find_one({"_id": ObjectId(category_id)})
    serialized = serialize_mongo_doc(updated)
    
    logger.info(f"Admin {admin['email']} updated category: {category_id}")
    return {"message": "Category updated successfully", "category": serialized}


# ============== SECURE IMAGE UPLOAD ENDPOINTS ==============

@api_router.post("/admin/upload/category-image")
@limiter.limit("10/minute")
async def admin_upload_category_image(
    request: Request,
    file: UploadFile = File(...),
    admin: dict = Depends(require_admin)
):
    """
    Upload a category image (admin only).
    
    Security:
    - Only JPEG, PNG, WEBP allowed
    - Max 1MB
    - Image validated and re-encoded
    - Stored as data URL
    
    Returns: { image_url: "data:image/jpeg;base64,..." }
    """
    # Read file content
    content = await file.read()
    
    # Validate and process
    processed_image, mime_type = validate_and_process_image(
        file_content=content,
        file_type=file.content_type or 'application/octet-stream',
        max_size=IMAGE_SIZE_LIMITS['category'],
        context="category image"
    )
    
    # Convert to data URL
    image_url = image_to_data_url(processed_image, mime_type)
    
    logger.info(f"Admin {admin['email']} uploaded category image ({len(processed_image)} bytes)")
    
    return {
        "imageUrl": image_url,
        "sizeBytes": len(processed_image),
        "message": "Image uploaded successfully"
    }


@api_router.post("/upload/product-images")
@limiter.limit("20/minute")
async def upload_product_images(
    request: Request,
    files: List[UploadFile] = File(...),
    scope=Depends(require_seller_scope("manage_listings"))
):
    user = scope.user
    """
    Upload product images (sellers only) with automatic optimization.
    
    Processing Pipeline:
    1. Validate MIME type and file header
    2. Verify image integrity
    3. Check minimum dimensions (600x600)
    4. Resize to max dimensions (1600x1600)
    5. Strip EXIF metadata (security)
    6. Compress to 100-300KB as WEBP
    
    Rules:
    - Only JPEG, PNG, WEBP input allowed
    - Max 3MB upload per image (compressed to ~200KB)
    - 1-5 images per product
    
    Returns: { images: ["data:image/webp;base64,..."], sizes_kb: [...] }
    """
    # Seller admission and lifecycle are enforced by require_seller_scope.
    # (isSeller is not authoritative: only 17 of 31 seller-role users carry it.)
    
    # Check image count
    if len(files) > MAX_IMAGES_PER_PRODUCT:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {MAX_IMAGES_PER_PRODUCT} images allowed per product"
        )
    
    if len(files) == 0:
        raise HTTPException(
            status_code=400,
            detail="At least one image is required"
        )
    
    image_urls = []
    sizes_kb = []
    
    for idx, file in enumerate(files):
        try:
            content = await file.read()
            
            # Validate and process with WEBP compression
            processed_image, mime_type = validate_and_process_product_image(
                file_content=content,
                file_type=file.content_type or 'application/octet-stream'
            )
            
            # Convert to data URL
            image_url = image_to_data_url(processed_image, mime_type)
            image_urls.append(image_url)
            sizes_kb.append(round(len(processed_image) / 1024, 1))
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error processing image {idx + 1}: {str(e)}")
            raise HTTPException(
                status_code=400,
                detail=f"Failed to process image {idx + 1}: {str(e)}"
            )
    
    total_size_kb = sum(sizes_kb)
    logger.info(f"Seller {user.get('email')} uploaded {len(image_urls)} images ({total_size_kb:.1f}KB total)")
    
    return {
        "images": image_urls,
        "count": len(image_urls),
        "sizesKb": sizes_kb,
        "total_size_kb": total_size_kb,
        "message": f"{len(image_urls)} image(s) optimized and uploaded successfully"
    }


@api_router.post("/upload/datasheet")
@limiter.limit("10/minute")
async def upload_datasheet(
    request: Request,
    file: UploadFile = File(...),
    scope=Depends(require_seller_scope("manage_listings"))
):
    user = scope.user
    """
    Upload a product datasheet (PDF only).
    
    Rules:
    - Only PDF files allowed
    - Max 10MB file size
    - Returns base64 data URL
    """
    # Seller admission and lifecycle are enforced by require_seller_scope.
    # (isSeller is not authoritative: only 17 of 31 seller-role users carry it.)
    
    # Validate file type
    content_type = file.content_type or ''
    filename = (file.filename or '').lower()
    
    if content_type != 'application/pdf' and not filename.endswith('.pdf'):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are allowed for datasheets"
        )
    
    # Read file content
    content = await file.read()
    
    # Validate file size (max 10MB)
    max_size = 10 * 1024 * 1024
    if len(content) > max_size:
        raise HTTPException(
            status_code=400,
            detail="Datasheet file too large. Maximum size: 10MB"
        )
    
    # Verify it's actually a PDF (check magic bytes)
    if not content.startswith(b'%PDF'):
        raise HTTPException(
            status_code=400,
            detail="Invalid PDF file"
        )
    
    # Convert to base64 data URL
    import base64
    b64_content = base64.b64encode(content).decode('utf-8')
    data_url = f"data:application/pdf;base64,{b64_content}"
    
    size_kb = len(content) / 1024
    logger.info(f"Seller {user.get('email')} uploaded datasheet ({size_kb:.1f}KB)")
    
    return {
        "url": data_url,
        "sizeKb": round(size_kb, 1),
        "filename": file.filename,
        "message": "Datasheet uploaded successfully"
    }


@api_router.delete("/admin/categories/{category_id}")
async def admin_delete_category(
    category_id: str,
    force: bool = Query(False),
    admin: dict = Depends(require_admin)
):
    """Soft-delete a category (admin only). Blocked if products/listings exist unless force=true."""
    existing = await db.categories.find_one({"_id": ObjectId(category_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Category not found")
    
    # Check for existing products - SSOT: Use seller_listings for listing count
    # SSOT: products carry `categoryId` (ObjectId). The previous filter used the
    # never-written `category_id`, so this count was always 0 and the in-use guard
    # could never fire. Dual read matches the documented compatibility pattern
    # (admin_list_categories, /products/by-category).
    category_oid = ObjectId(category_id)
    product_count = await db.products.count_documents({
        "$or": [
            {"categoryId": category_oid},
            {"category_id": str(category_id)}
        ]
    })
    listing_count = await db.sellerListings.count_documents({"status": {"$in": ["active", "paused", "draft"]}})
    
    if (product_count > 0 or listing_count > 0) and not force:
        raise HTTPException(
            status_code=400, 
            detail=f"Cannot delete category. It has {product_count} products and {listing_count} listings. Use force=true to soft-delete anyway."
        )
    
    # Soft delete (set isActive = False) - SSOT: camelCase
    await db.categories.update_one(
        {"_id": ObjectId(category_id)},
        {"$set": {
            "isActive": False,
            "deletedAt": datetime.now(timezone.utc),
            "deletedBy": str(admin["_id"])
        }}
    )
    
    logger.info(f"Admin {admin['email']} soft-deleted category: {category_id}")
    return {"message": "Category deactivated successfully"}

# === Spec Template Admin Endpoints ===

@api_router.get("/admin/spec-templates")
async def admin_list_spec_templates(
    admin: dict = Depends(require_admin),
    category_id: Optional[str] = None,
    include_inactive: bool = Query(False)
):
    """List all specification templates (admin only)"""
    query = {}
    if not include_inactive:
        query["isActive"] = {"$ne": False}  # SSOT: camelCase
    if category_id:
        query["categoryId"] = category_id  # SSOT: camelCase
    
    templates = await db.specTemplates.find(query).to_list(length=100)
    
    # Safe serialization
    serialized_templates = []
    for template in templates:
        serialized = serialize_mongo_doc(template)
        # Get category name
        try:
            cat = await db.categories.find_one({"_id": ObjectId(template.get("category_id", ""))})
            serialized["categoryName"] = cat["name"] if cat else "Unknown"
        except Exception:
            serialized["categoryName"] = "Unknown"
        serialized_templates.append(serialized)
    
    return {"templates": serialized_templates, "total": len(serialized_templates)}

@api_router.get("/admin/spec-templates/{template_id}")
async def admin_get_spec_template(
    template_id: str,
    admin: dict = Depends(require_admin)
):
    """Get a specific spec template (admin only)"""
    try:
        template = await db.specTemplates.find_one({"_id": ObjectId(template_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid template ID format")
    
    if not template:
        raise HTTPException(status_code=404, detail="Spec template not found")
    
    # Safe serialization
    serialized = serialize_mongo_doc(template)
    try:
        cat = await db.categories.find_one({"_id": ObjectId(template.get("category_id", ""))})
        serialized["categoryName"] = cat["name"] if cat else "Unknown"
    except Exception:
        serialized["categoryName"] = "Unknown"
    
    return {"template": serialized}

@api_router.post("/admin/spec-templates")
async def admin_create_spec_template(
    template: AdminSpecTemplateCreate,
    admin: dict = Depends(require_admin)
):
    """Create a new specification template (admin only)"""
    # Verify category exists - SSOT: use camelCase field
    category = await db.categories.find_one({"_id": ObjectId(template.categoryId)})
    if not category:
        raise HTTPException(status_code=400, detail="Category not found")
    
    category_oid = ObjectId(template.categoryId)
    
    # Check for duplicate name in same category - SSOT: use camelCase
    existing = await db.specTemplates.find_one({
        "categoryId": category_oid,
        "name": {"$regex": f"^{template.name}$", "$options": "i"}
    })
    if existing:
        raise HTTPException(status_code=400, detail="Spec template with this name already exists in this category")
    
    template_doc = {
        "_id": ObjectId(),
        "name": template.name,
        "categoryId": category_oid,  # FIXED: Store as ObjectId
        "fields": [field.model_dump() for field in template.fields],
        "isActive": True,  # SSOT: camelCase
        "createdAt": datetime.now(timezone.utc),
        "createdBy": str(admin["_id"]),
        "updatedAt": datetime.now(timezone.utc),
        # Raw material template fields
        "templateType": template.templateType or "standard",
        "formulaType": template.formulaType,
        "supportedShapes": template.supportedShapes or []
    }
    
    await db.specTemplates.insert_one(template_doc)
    
    # Safe serialization
    serialized = serialize_mongo_doc(template_doc)
    
    logger.info(f"Admin {admin['email']} created spec template: {template.name}")
    return {"message": "Spec template created successfully", "template": serialized}

@api_router.patch("/admin/spec-templates/{template_id}")
async def admin_update_spec_template(
    template_id: str,
    updates: AdminSpecTemplateUpdate,
    admin: dict = Depends(require_admin)
):
    """Update a specification template (admin only)"""
    try:
        existing = await db.specTemplates.find_one({"_id": ObjectId(template_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid template ID format")
    
    if not existing:
        raise HTTPException(status_code=404, detail="Spec template not found")
    
    update_data = {"updatedAt": datetime.now(timezone.utc)}  # SSOT: camelCase
    
    if updates.name is not None:
        update_data["name"] = updates.name
    if updates.fields is not None:
        update_data["fields"] = [field.model_dump() for field in updates.fields]
    if updates.isActive is not None:
        update_data["isActive"] = updates.isActive  # SSOT: camelCase in DB
    # Raw material template fields
    if updates.templateType is not None:
        update_data["templateType"] = updates.templateType
    if updates.formulaType is not None:
        update_data["formulaType"] = updates.formulaType
    if updates.supportedShapes is not None:
        update_data["supportedShapes"] = updates.supportedShapes
    
    await db.specTemplates.update_one({"_id": ObjectId(template_id)}, {"$set": update_data})
    
    updated = await db.specTemplates.find_one({"_id": ObjectId(template_id)})
    serialized = serialize_mongo_doc(updated)
    
    logger.info(f"Admin {admin['email']} updated spec template: {template_id}")
    return {"message": "Spec template updated successfully", "template": serialized}
# GET SPEC TEMPLATE BY ID
# ===============================
@api_router.get("/spec-templates/{template_id}")
async def get_spec_template(template_id: str):
    try:
        template = await db.specTemplates.find_one(
            {"_id": ObjectId(template_id)}
        )
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid template ID")

    if not template:
        raise HTTPException(status_code=404, detail="Spec template not found")

    return serialize_mongo_doc(template)


@api_router.get("/spec-templates/by-category/{category_id}")
async def get_spec_templates_by_category(category_id: str):
    """
    Get all active spec templates for a category.
    Used for product pages to load calculator configuration for raw materials.
    
    Returns isRawMaterial=True if:
    - Category has categoryType='raw_material' OR
    - Any spec template has templateType='raw_material'
    """
    try:
        category_oid = ObjectId(category_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid category ID")
    
    # Get category to check type
    category = await db.categories.find_one({"_id": category_oid})
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    
    # Get templates for this category
    templates = await db.specTemplates.find({
        "categoryId": category_oid,
        "isActive": {"$ne": False}
    }).to_list(100)
    
    # Check if category OR any template is raw_material type
    is_raw_material = category.get("categoryType") == "raw_material"
    
    # Also check templates for raw_material type
    raw_material_template = None
    for t in templates:
        if t.get("templateType") == "raw_material":
            is_raw_material = True
            raw_material_template = t
            break
    
    # Serialize templates
    serialized_templates = [serialize_mongo_doc(t) for t in templates]
    
    return {
        "category": {
            "_id": str(category["_id"]),
            "name": category.get("name"),
            "categoryType": category.get("categoryType", "standard")
        },
        "templates": serialized_templates,
        "isRawMaterial": is_raw_material,
        # Include raw material template config if exists
        "rawMaterialTemplate": serialize_mongo_doc(raw_material_template) if raw_material_template else None
    }


@api_router.get("/products/{product_id}/raw-material-config")
async def get_product_raw_material_config(product_id: str):
    """
    Get raw material calculator configuration for a product.
    Used by buyers to see calculator on product pages.
    
    Returns:
    - isRawMaterial: boolean
    - calculatorConfig: shape, fields, formula info
    - materials: list of available materials with densities
    """
    try:
        product_oid = ObjectId(product_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID")
    
    # Get product
    product = await db.products.find_one({"_id": product_oid})
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Get category
    category_id = product.get("categoryId")
    if not category_id:
        return {"isRawMaterial": False, "message": "Product has no category"}
    
    category = await db.categories.find_one({"_id": category_id})
    if not category:
        return {"isRawMaterial": False, "message": "Category not found"}
    
    # Check category type
    is_raw_material = category.get("categoryType") == "raw_material"
    
    # Get spec templates for this category
    templates = await db.specTemplates.find({
        "categoryId": category_id,
        "isActive": {"$ne": False}
    }).to_list(100)
    
    # Find raw material template
    raw_material_template = None
    for t in templates:
        if t.get("templateType") == "raw_material":
            is_raw_material = True
            raw_material_template = t
            break
    
    if not is_raw_material:
        return {"isRawMaterial": False}
    
    # Get materials list
    materials = await db.materials.find({}).to_list(100)
    
    # Build calculator config from template
    calculator_config = None
    if raw_material_template:
        calculator_config = {
            "templateId": str(raw_material_template["_id"]),
            "templateName": raw_material_template.get("name"),
            "formulaType": raw_material_template.get("formulaType"),
            "supportedShapes": raw_material_template.get("supportedShapes", []),
            "fields": raw_material_template.get("fields", [])
        }
    
    return {
        "isRawMaterial": True,
        "product": {
            "_id": str(product["_id"]),
            "name": product.get("name"),
            "categoryId": str(category_id)
        },
        "category": {
            "_id": str(category["_id"]),
            "name": category.get("name"),
            "categoryType": category.get("categoryType", "standard")
        },
        "calculatorConfig": calculator_config,
        "materials": [{"name": m.get("name"), "density": m.get("density")} for m in materials]
    }

    
@api_router.delete("/admin/spec-templates/{template_id}")
async def admin_delete_spec_template(
    template_id: str,
    force: bool = Query(False),
    admin: dict = Depends(require_admin)
):
    """
    Soft-delete a spec template (admin only).
    
    ARCHITECTURAL FIX: Automatically removes template reference from all products.
    """

    # Validate ObjectId
    try:
        template_oid = ObjectId(template_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid template ID format")

    # Check if template exists
    existing = await db.specTemplates.find_one({"_id": template_oid})
    if not existing:
        raise HTTPException(status_code=404, detail="Spec template not found")

    # Count products using this template
    product_count = await db.products.count_documents({
        "specTemplateIds": template_oid
    })

    if product_count > 0 and not force:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete spec template. {product_count} products use this template. Use force=true to soft-delete anyway."
        )

    # ARCHITECTURAL FIX: Remove template reference from all products
    # This ensures no orphan references
    cleanup_result = await db.products.update_many(
        {"specTemplateIds": template_oid},
        {"$pull": {"specTemplateIds": template_oid}}
    )
    
    if cleanup_result.modified_count > 0:
        logger.info(f"Cleaned up template reference from {cleanup_result.modified_count} products")

    # Soft delete the template
    await db.specTemplates.update_one(
        {"_id": template_oid},
        {"$set": {
            "isActive": False,
            "deletedAt": datetime.now(timezone.utc),
            "deletedBy": str(admin["_id"])
        }}
    )

    logger.info(f"Admin {admin['email']} soft-deleted spec template: {template_id}")

    return {
        "message": "Spec template deactivated successfully",
        "productsUpdated": cleanup_result.modified_count
    }


@api_router.post("/admin/products/cleanup-template-refs")
async def admin_cleanup_template_refs(
    admin: dict = Depends(require_admin)
):
    """
    ARCHITECTURAL FIX: Cleanup invalid template references from all products.
    
    This endpoint:
    1. Gets all valid template IDs from specTemplates collection
    2. Scans all products with specTemplateIds
    3. Removes any template IDs that don't exist or are inactive
    4. Returns summary of cleanup
    
    Run this once to fix existing data integrity issues.
    """
    # Get all valid template IDs (active templates)
    valid_templates = await db.specTemplates.find(
        {"isActive": {"$ne": False}},
        {"_id": 1, "categoryId": 1}
    ).to_list(length=None)
    
    valid_template_ids = {str(t["_id"]): str(t.get("categoryId", "")) for t in valid_templates}
    
    # Find all products with specTemplateIds
    products = await db.products.find(
        {"specTemplateIds": {"$exists": True, "$ne": []}},
        {"_id": 1, "name": 1, "categoryId": 1, "specTemplateIds": 1}
    ).to_list(length=None)
    
    cleaned_count = 0
    invalid_refs_removed = 0
    category_mismatch_removed = 0
    products_cleaned = []
    
    for product in products:
        product_id = product["_id"]
        product_category = str(product.get("categoryId", ""))
        current_template_ids = product.get("specTemplateIds", [])
        
        valid_for_product = []
        removed = []
        
        for tid in current_template_ids:
            tid_str = str(tid)
            
            # Check if template exists and is active
            if tid_str not in valid_template_ids:
                removed.append({"id": tid_str, "reason": "not_found_or_inactive"})
                invalid_refs_removed += 1
                continue
            
            # Check category match
            template_category = valid_template_ids[tid_str]
            if template_category and template_category != product_category:
                removed.append({"id": tid_str, "reason": "category_mismatch"})
                category_mismatch_removed += 1
                continue
            
            # Valid
            valid_for_product.append(tid)
        
        # Update product if any templates were removed
        if len(valid_for_product) != len(current_template_ids):
            await db.products.update_one(
                {"_id": product_id},
                {"$set": {"specTemplateIds": valid_for_product}}
            )
            cleaned_count += 1
            products_cleaned.append({
                "productId": str(product_id),
                "name": product.get("name", "Unknown"),
                "removed": removed
            })
    
    logger.info(f"Admin {admin['email']} ran template cleanup: {cleaned_count} products cleaned")
    
    return {
        "message": f"Cleanup complete. {cleaned_count} products updated.",
        "summary": {
            "productsScanned": len(products),
            "productsCleaned": cleaned_count,
            "invalidRefsRemoved": invalid_refs_removed,
            "categoryMismatchRemoved": category_mismatch_removed,
            "validTemplatesCount": len(valid_template_ids)
        },
        "details": products_cleaned if cleaned_count <= 50 else f"{cleaned_count} products cleaned (details truncated)"
    }


@api_router.post("/admin/data-integrity/migrate")
async def admin_data_integrity_migration(
    admin: dict = Depends(require_admin)
):
    """
    ENTERPRISE DATA INTEGRITY MIGRATION
    
    This endpoint performs a comprehensive database migration:
    
    STEP 1: Convert specTemplates.categoryId string → ObjectId
    STEP 2: Convert products.categoryId string → ObjectId
    STEP 3: Remove orphan template references from products
    STEP 4: Enforce category matching (remove cross-category refs)
    
    Run this ONCE to fix all existing data integrity issues.
    """
    results = {
        "step1_specTemplates_categoryId_converted": 0,
        "step2_products_categoryId_converted": 0,
        "step3_orphan_refs_removed": 0,
        "step4_category_mismatch_removed": 0,
        "errors": []
    }
    
    # STEP 1: Convert specTemplates.categoryId string → ObjectId
    try:
        spec_templates = await db.specTemplates.find({}).to_list(length=None)
        for template in spec_templates:
            category_id = template.get("categoryId")
            if category_id and isinstance(category_id, str):
                try:
                    # Convert string to ObjectId
                    await db.specTemplates.update_one(
                        {"_id": template["_id"]},
                        {"$set": {"categoryId": ObjectId(category_id)}}
                    )
                    results["step1_specTemplates_categoryId_converted"] += 1
                except Exception as e:
                    results["errors"].append(f"Template {template['_id']}: {str(e)}")
    except Exception as e:
        results["errors"].append(f"Step 1 error: {str(e)}")
    
    # STEP 2: Convert products.categoryId string → ObjectId
    try:
        products = await db.products.find({}).to_list(length=None)
        for product in products:
            category_id = product.get("categoryId")
            if category_id and isinstance(category_id, str):
                try:
                    await db.products.update_one(
                        {"_id": product["_id"]},
                        {"$set": {"categoryId": ObjectId(category_id)}}
                    )
                    results["step2_products_categoryId_converted"] += 1
                except Exception as e:
                    results["errors"].append(f"Product {product['_id']}: {str(e)}")
    except Exception as e:
        results["errors"].append(f"Step 2 error: {str(e)}")
    
    # STEP 3: Remove orphan template references
    try:
        # Get all valid template IDs
        valid_templates = await db.specTemplates.find(
            {"isActive": {"$ne": False}},
            {"_id": 1}
        ).to_list(length=None)
        valid_template_ids = set(str(t["_id"]) for t in valid_templates)
        
        # Scan products
        products = await db.products.find(
            {"specTemplateIds": {"$exists": True, "$ne": []}}
        ).to_list(length=None)
        
        for product in products:
            current_ids = product.get("specTemplateIds", [])
            valid_ids = [
                tid for tid in current_ids
                if str(tid) in valid_template_ids
            ]
            
            if len(valid_ids) != len(current_ids):
                orphan_count = len(current_ids) - len(valid_ids)
                results["step3_orphan_refs_removed"] += orphan_count
                await db.products.update_one(
                    {"_id": product["_id"]},
                    {"$set": {"specTemplateIds": valid_ids}}
                )
    except Exception as e:
        results["errors"].append(f"Step 3 error: {str(e)}")
    
    # STEP 4: Enforce category matching
    try:
        # Refresh products after step 3
        products = await db.products.find(
            {"specTemplateIds": {"$exists": True, "$ne": []}}
        ).to_list(length=None)
        
        for product in products:
            product_category = product.get("categoryId")
            if not product_category:
                continue
            
            product_category_str = str(product_category)
            current_ids = product.get("specTemplateIds", [])
            
            # Find valid templates matching category
            valid_for_category = []
            for tid in current_ids:
                template = await db.specTemplates.find_one({"_id": tid})
                if template:
                    template_category = template.get("categoryId")
                    if template_category and str(template_category) == product_category_str:
                        valid_for_category.append(tid)
                    else:
                        results["step4_category_mismatch_removed"] += 1
            
            if len(valid_for_category) != len(current_ids):
                await db.products.update_one(
                    {"_id": product["_id"]},
                    {"$set": {"specTemplateIds": valid_for_category}}
                )
    except Exception as e:
        results["errors"].append(f"Step 4 error: {str(e)}")
    
    logger.info(f"Admin {admin['email']} ran data integrity migration: {results}")
    
    return {
        "message": "Data integrity migration complete",
        "results": results,
        "totalFixes": (
            results["step1_specTemplates_categoryId_converted"] +
            results["step2_products_categoryId_converted"] +
            results["step3_orphan_refs_removed"] +
            results["step4_category_mismatch_removed"]
        )
    }


# === Product Admin Endpoints ===

@api_router.get("/admin/products")
async def admin_list_products(
    admin: dict = Depends(require_admin),
    category_id: Optional[str] = None,
    search: Optional[str] = None,
    include_inactive: bool = Query(False),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """List all products in master catalog (admin only)"""
    query = {}
    if not include_inactive:
        query["isActive"] = {"$ne": False}  # SSOT: camelCase
    if category_id:
        query["categoryId"] = ObjectId(category_id) if ObjectId.is_valid(category_id) else category_id  # SSOT: camelCase
    if search:
        query["$or"] = [
            {"name": {"$regex": search, "$options": "i"}},
            {"family": {"$regex": search, "$options": "i"}},
            {"variant": {"$regex": search, "$options": "i"}}
        ]
    
    skip = (page - 1) * limit
    total = await db.products.count_documents(query)
    products = await db.products.find(query).skip(skip).limit(limit).to_list(length=limit)
    
    # Serialize all products to prevent ObjectId serialization errors
    serialized_products = []
    for product in products:
        # Safe serialization of entire document
        serialized = serialize_mongo_doc(product)
        product_id = serialized.get("_id")
        product_name = serialized.get("name")
        
        # Get category name - CANONICAL: categoryId is ObjectId
        try:
            category_id = product.get("categoryId")
            if category_id:
                cat_oid = category_id if isinstance(category_id, ObjectId) else ObjectId(category_id)
                cat = await db.categories.find_one({"_id": cat_oid})
                serialized["categoryName"] = cat["name"] if cat else "[Deleted Category]"
                serialized["category_exists"] = cat is not None
            else:
                serialized["categoryName"] = "[No Category]"
                serialized["category_exists"] = False
        except Exception:
            serialized["categoryName"] = "[Invalid Category]"
            serialized["category_exists"] = False
        
        # Count active listings from seller_listings collection
        # SSOT: Use productId (ObjectId) for joins
        try:
            product_oid = ObjectId(product_id) if isinstance(product_id, str) else product_id
            listing_count = await db.sellerListings.count_documents({
                "productId": product_oid,
                "status": "active"
            })
            serialized["listingCount"] = listing_count
        except Exception:
            serialized["listingCount"] = 0
        serialized_products.append(serialized)
    
    # DATA INTEGRITY LOG: Verify response structure
    response_data = {
        "products": serialized_products,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1
    }
    logger.info(f"[DATA INTEGRITY] /api/admin/products: total={total}, page={page}, pages={response_data['pages']}, result_count={len(serialized_products)}")
    
    return response_data

@api_router.get("/admin/products/{product_id}")
async def admin_get_product(
    product_id: str,
    admin: dict = Depends(require_admin)
):
    """Get a specific product (admin only)"""
    try:
        product = await db.products.find_one({"_id": ObjectId(product_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Safe serialization
    serialized = serialize_mongo_doc(product)
    
    # Get category
    try:
        cat = await db.categories.find_one({"_id": ObjectId(product.get("category_id", ""))})
        serialized["categoryName"] = cat["name"] if cat else "Unknown"
    except Exception:
        serialized["categoryName"] = "Unknown"
    
    # Get spec template if exists
    if product.get("spec_template_id"):
        try:
            template = await db.specTemplates.find_one({"_id": ObjectId(product["spec_template_id"])})
            if template:
                serialized["specTemplate"] = serialize_mongo_doc(template)
        except Exception:
            pass
    
    # Get active seller_listings for this product (match by product_id or product_name)
    try:
        product_id = serialized.get("_id")
        product_name = serialized.get("name")
        
        # Try product_id first, fallback to product_name
        listings = await db.sellerListings.find({
            "productId": product_id,
            "status": "active"
        }).to_list(length=50)
        
        if not listings and product_name:
            listings = await db.sellerListings.find({
                "productName": product_name,
                "status": "active"
            }).to_list(length=50)
        
        serialized_listings = []
        for listing in listings:
            serialized_listing = serialize_mongo_doc(listing)
            try:
                # SSOT: Use sellerId (camelCase, ObjectId)
                seller_oid = listing.get("sellerId")
                seller = await db.users.find_one({"_id": seller_oid}) if seller_oid else None
                serialized_listing["sellerName"] = seller.get("businessName", "Unknown") if seller else "Unknown"
            except Exception:
                serialized_listing["sellerName"] = "Unknown"
            serialized_listings.append(serialized_listing)
        
        serialized["listings"] = serialized_listings
        serialized["listingCount"] = len(serialized_listings)
    except Exception:
        serialized["listings"] = []
        serialized["listingCount"] = 0
    
    return {"product": serialized}


# ==================== SPEC TEMPLATE VALIDATION HELPER ====================

async def validate_spec_template_ids(
    template_ids: List[str],
    category_id: str,
    db_instance
) -> List[ObjectId]:
    """
    ARCHITECTURAL FIX: Strict validation of spec template IDs.
    
    Validates that each template:
    1. Exists in specTemplates collection
    2. Is active (isActive != false)
    3. Has matching categoryId
    
    Returns list of validated ObjectIds.
    Raises HTTPException if any validation fails.
    """
    if not template_ids:
        return []
    
    validated_oids = []
    category_oid = ObjectId(category_id) if isinstance(category_id, str) else category_id
    category_id_str = str(category_oid)
    
    for template_id in template_ids:
        # Step 1: Convert to ObjectId safely
        try:
            template_oid = ObjectId(template_id)
        except Exception:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "Invalid template ID format",
                    "templateId": template_id,
                    "message": f"Template ID '{template_id}' is not a valid ObjectId"
                }
            )
        
        # Step 2: Fetch template from DB
        template = await db_instance.specTemplates.find_one({"_id": template_oid})
        
        if not template:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "Template not found",
                    "templateId": template_id,
                    "message": f"Spec template '{template_id}' does not exist"
                }
            )
        
        # Step 3: Check if template is active
        if template.get("isActive") == False:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "Template is inactive",
                    "templateId": template_id,
                    "message": f"Spec template '{template_id}' has been deactivated"
                }
            )
        
        # Step 4: Check category match
        template_category = template.get("categoryId")
        template_category_str = str(template_category) if template_category else None
        
        if template_category_str != category_id_str:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "Category mismatch",
                    "templateId": template_id,
                    "templateCategory": template_category_str,
                    "productCategory": category_id_str,
                    "message": f"Spec template '{template_id}' belongs to a different category"
                }
            )
        
        validated_oids.append(template_oid)
    
    return validated_oids


@api_router.post("/admin/products")
async def admin_create_product(
    product: AdminProductCreate,
    admin: dict = Depends(require_admin)
):
    """
    Create a new product in master catalog (admin only).
    
    PRODUCT IDENTITY GOVERNANCE:
    - Products are uniquely identified by: (name, category_id, spec_template_id, normalized_spec_hash)
    - Duplicate products are prevented at database level
    - If a product with the same identity exists, returns that product
    
    Products are structural definitions only:
    - Define WHAT can be sold
    - Assign specification templates (multiple allowed)
    - NO manufacturer, NO pricing, NO values
    
    Sellers create listings using these products.
    """
    # Initialize identity service
    identity_service = ProductIdentityService(db)
    
    # Verify category exists - SSOT: Use camelCase field from Pydantic model
    try:
        category = await db.categories.find_one({"_id": ObjectId(product.categoryId)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid category ID")
    
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    
    # ARCHITECTURAL FIX: Strict validation of specTemplateIds
    spec_template_ids = list(product.specTemplateIds) if product.specTemplateIds else []
    
    # Validate all templates: exist, active, matching category
    validated_template_oids = await validate_spec_template_ids(
        spec_template_ids,
        product.categoryId,
        db
    )
    
    # Gather spec fields from validated templates for hash
    spec_fields = {}
    for template_oid in validated_template_oids:
        template = await db.specTemplates.find_one({"_id": template_oid})
        if template and template.get("fields"):
            for field in template["fields"]:
                key = field.get("key", field.get("name", ""))
                spec_fields[key] = ""  # Empty placeholder
    
    # Generate normalized spec hash for product identity
    spec_hash = identity_service.generate_spec_hash(spec_fields)
    normalized_specs = identity_service.normalize_specifications(spec_fields)
    
    # Check for duplicate using identity signature
    existing_product = await identity_service.find_existing_product(
        name=product.name,
        category_id=product.categoryId,
        spec_template_id=str(validated_template_oids[0]) if validated_template_oids else None,
        specifications=spec_fields
    )
    
    if existing_product:
        # Return existing product instead of creating duplicate
        logger.info(f"Product identity match found: {existing_product['_id']} for {product.name}")
        return {
            "message": "Product with this identity already exists",
            "product": existing_product,
            "isExisting": True
        }
    
    # Create new product with identity hash
    # SSOT: ALL fields use camelCase - NO snake_case duplicates
    from datetime import timezone as tz
    now = datetime.now(tz.utc)
    
    # Get category for categoryName
    category = await db.categories.find_one({"_id": ObjectId(product.categoryId)})
    category_name = category.get("name", "Unknown") if category else "Unknown"
    
    # Generate SEO-optimized slug
    from services.seo_service import seo_service, SEO_VERSION as _SEO_V_ADMIN_CREATE
    existing_slugs = await db.products.distinct("slug")
    seo_slug = seo_service.generate_seo_slug(product.name, category_name, existing_slugs)
    
    # Pre-generate ALL SEO data for storage (SEO v5 enforcement)
    seo_title = seo_service.generate_seo_title(product.name, category_name)
    seo_description = seo_service.generate_seo_description(product.name, category_name, 0)
    seo_content = seo_service.generate_seo_content(
        product.name, category_name, {}, product.description, 0, []
    )
    
    product_doc = {
        "_id": ObjectId(),
        "name": product.name,
        "slug": seo_slug,  # SEO-optimized slug
        # SSOT: Use camelCase ONLY
        "categoryId": ObjectId(product.categoryId),
        "categoryName": category_name,  # SSOT: Include category name
        "description": product.description,
        # SEO fields - pre-generated for performance (SEO v5)
        "seoTitle": seo_title,
        "seoDescription": seo_description,
        "seoContent": seo_content,
        "seoVersion": _SEO_V_ADMIN_CREATE,
        "seoGeneratedAt": now.isoformat(),
        "legacyIds": [],  # Will store old IDs for 301 redirects
        # Admin provides mandatory product cover image - Firebase URL
        "coverImageUrl": product.coverImageUrl,  # SSOT: camelCase
        # ARCHITECTURAL FIX: Use validated ObjectIds directly
        "specTemplateIds": validated_template_oids,
        "specTemplateVersions": [],  # Will be populated on first use
        "unit": product.unit,
        "family": product.family,
        "variant": product.variant,
        # Status and timestamps - camelCase
        "isActive": True,
        "createdAt": now,
        "createdBy": admin["_id"],  # ObjectId
        "updatedAt": now
    }
    
    try:
        await db.products.insert_one(product_doc)
        # Queue SEO for the new product. Never fails the create.
        from services.seo_refresh_queue import enqueue_for_product as _enqueue_seo_product
        await _enqueue_seo_product(db, product_doc["_id"], "product_created")
    except Exception as e:
        # Handle race condition - another request created the product
        if "duplicate key error" in str(e).lower() or "E11000" in str(e):
            existing_product = await identity_service.find_existing_product(
                name=product.name,
                category_id=product.categoryId,
                spec_template_id=spec_template_ids[0] if spec_template_ids else None,
                specifications=spec_fields
            )
            if existing_product:
                return {
                    "message": "Product with this identity already exists",
                    "product": existing_product,
                    "isExisting": True  # SSOT: camelCase
                }
        raise
    
    # Safe serialization before returning
    serialized = serialize_mongo_doc(product_doc)
    
    logger.info(f"Admin {admin['email']} created product: {product.name}")
    return {"message": "Product created successfully", "product": serialized, "isNew": True}  # SSOT: camelCase

@api_router.patch("/admin/products/{product_id}")
async def admin_update_product(
    product_id: str,
    updates: AdminProductUpdate,
    admin: dict = Depends(require_admin)
):
    """Update a product in master catalog (admin only)"""
    try:
        existing = await db.products.find_one({"_id": ObjectId(product_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID format")
    
    if not existing:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # SSOT: camelCase for all fields
    update_data = {"updatedAt": datetime.now(timezone.utc)}
    
    if updates.name is not None:
        # Check for duplicate name using camelCase field
        dup = await db.products.find_one({
            "_id": {"$ne": ObjectId(product_id)},
            "categoryId": existing.get("categoryId"),
            "name": {"$regex": f"^{updates.name}$", "$options": "i"}
        })
        if dup:
            raise HTTPException(status_code=400, detail="Product with this name already exists in this category")
        update_data["name"] = updates.name
    
    if updates.description is not None:
        update_data["description"] = updates.description
    
    # ARCHITECTURAL FIX: Strict validation of specTemplateIds
    if updates.specTemplateIds is not None:
        # Get the product's category for validation
        product_category_id = existing.get("categoryId")
        if not product_category_id:
            raise HTTPException(status_code=400, detail="Product has no category assigned")
        
        # Validate all templates: exist, active, matching category
        validated_template_oids = await validate_spec_template_ids(
            updates.specTemplateIds,
            str(product_category_id),
            db
        )
        update_data["specTemplateIds"] = validated_template_oids
    
    if updates.family is not None:
        update_data["family"] = updates.family
    if updates.variant is not None:
        update_data["variant"] = updates.variant
    if updates.coverImageUrl is not None:
        update_data["coverImageUrl"] = updates.coverImageUrl
    if updates.unit is not None:
        update_data["unit"] = updates.unit
    if updates.isActive is not None:
        update_data["isActive"] = updates.isActive
    
    # Ordering (SEO race fix): compute every product and SEO field first, persist the
    # complete update in ONE write, and enqueue the SEO refresh only after that write.
    # The worker then reads the latest stored content and its source guard rejects
    # any stale result.
    from services.seo_service import seo_service, SEO_VERSION as _SEO_V
    from services.seo_refresh_queue import SEORefreshQueue as _SEOQ, ENTITY_PRODUCT as _SEO_PRODUCT
    from services.seo_content_validation import SEO_STATUS_PENDING

    # Only changes to fields that feed SEO (name, description, specs, family, variant,
    # category, unit) invalidate the stored approval.
    from services.seo_source_fingerprint import seo_revocation_update, touches_seo_source
    seo_relevant = touches_seo_source(update_data) or "name" in update_data
    revocation = seo_revocation_update(update_data, SEO_STATUS_PENDING)
    if revocation:
        # Previously approved text is no longer validated against the new content.
        update_data.update(revocation)
        update_data["seoValidatedAt"] = datetime.now(timezone.utc)

    # Regeneration is computed from the ACTUAL post-update document, not a second write.
    merged = {**existing, **update_data}
    # Manual SEO is never regenerated or overwritten (seoManuallyEdited protection).
    regen_needed = (
        not merged.get("seoManuallyEdited")
        and ("name" in update_data or seo_service.should_regenerate_seo(merged))
    )
    if regen_needed:
        category = await db.categories.find_one({"_id": merged.get("categoryId")})
        category_name = category.get("name") if category else None
        existing_slugs = await db.products.distinct("slug", {"_id": {"$ne": ObjectId(product_id)}})
        seo_update = {
            "seoTitle": seo_service.generate_seo_title(merged["name"], category_name),
            "seoDescription": seo_service.generate_seo_description(merged["name"], category_name, 0),
            "seoContent": seo_service.generate_seo_content(
                merged["name"], category_name, merged.get("specifications", {}),
                merged.get("description"), 0, []
            ),
            "seoVersion": _SEO_V,
            "seoGeneratedAt": datetime.now(timezone.utc).isoformat(),
        }
        if "name" in update_data or not merged.get("slug"):
            seo_update["slug"] = seo_service.generate_seo_slug(merged["name"], category_name, existing_slugs)
        update_data.update(seo_update)
        # A regenerated text is never approved until the worker validates it.
        if not seo_relevant:
            update_data["seoValidationStatus"] = SEO_STATUS_PENDING

    # Single persisted write of the complete update (manual SEO fields are never
    # generated here, and seoManuallyEdited is left untouched).
    await db.products.update_one({"_id": ObjectId(product_id)}, {"$set": update_data})

    # Enqueue only after the complete update is persisted. If the enqueue fails the
    # product stays PENDING (hidden): it can never keep an outdated approval.
    try:
        await _SEOQ(db).enqueue(_SEO_PRODUCT, product_id, "product_updated")
    except Exception as _seo_exc:
        logger.error(f"SEO refresh enqueue failed for product {product_id}: {type(_seo_exc).__name__}")

    updated = await db.products.find_one({"_id": ObjectId(product_id)})
    
    # Safe serialization
    serialized = serialize_mongo_doc(updated)
    
    logger.info(f"Admin {admin['email']} updated product: {product_id}")
    return {"message": "Product updated successfully", "product": serialized}

@api_router.delete("/admin/products/{product_id}")
async def admin_delete_product(
    product_id: str,
    force: bool = Query(False),
    admin: dict = Depends(require_admin)
):
    """Soft-delete a product from master catalog (admin only). Blocked if seller listings exist unless force=true."""
    existing = await db.products.find_one({"_id": ObjectId(product_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Check for existing seller_listings (match by product_name)
    listing_count = await db.sellerListings.count_documents({
        "productName": existing.get("name"),
        "status": "active"
    })
    
    if listing_count > 0 and not force:
        raise HTTPException(
            status_code=400, 
            detail=f"Cannot delete product. {listing_count} active seller listings exist. Use force=true to soft-delete anyway."
        )
    
    soft_result = await db.products.update_one(
        {"_id": ObjectId(product_id)},
        {"$set": {
            "isActive": False,  # SSOT: camelCase
            "deletedAt": datetime.now(timezone.utc),
            "deletedBy": str(admin["_id"])
        }}
    )
    # Enqueue only after a confirmed write, so the public SEO/sitemap drops the product.
    if soft_result.matched_count == 1:
        from services.seo_refresh_queue import enqueue_for_product as _enqueue_seo_product
        await _enqueue_seo_product(db, ObjectId(product_id), "product_deactivated")
    
    logger.info(f"Admin {admin['email']} soft-deleted product: {product_id}")
    return {"message": "Product deactivated successfully"}

# === Admin User Management ===

@api_router.get("/admin/users")
async def admin_list_users(
    admin: dict = Depends(require_admin),
    search: Optional[str] = None,
    status: Optional[str] = None,  # active, deleted, all
    is_seller: Optional[bool] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """List all users (admin only) - SSOT: camelCase"""
    query = {}
    
    # SSOT: Use camelCase field names
    if status == "active":
        query["accountStatus"] = {"$ne": "deleted"}
    elif status == "deleted":
        query["accountStatus"] = "deleted"
    
    if is_seller is not None:
        # isSeller flag or check GST status
        if is_seller:
            query["$or"] = [
                {"isSeller": True},
                {"gst.status": "verified"}
            ]
        else:
            query["$and"] = [
                {"$or": [{"isSeller": False}, {"isSeller": {"$exists": False}}]},
                {"$or": [{"gst.status": {"$ne": "verified"}}, {"gst": {"$exists": False}}]}
            ]
    
    if search:
        # SSOT: Use camelCase field names in profile
        query["$or"] = [
            {"email": {"$regex": search, "$options": "i"}},
            {"profile.businessName": {"$regex": search, "$options": "i"}},
            {"profile.phone": {"$regex": search, "$options": "i"}}
        ]
    
    skip = (page - 1) * limit
    total = await db.users.count_documents(query)
    users = await db.users.find(query).skip(skip).limit(limit).to_list(length=limit)
    
    # Get all user IDs for batch subscription lookup
    user_ids = [u["_id"] for u in users]
    
    # Batch fetch subscriptions - SSOT: userId is ObjectId
    subscriptions_cursor = db.subscriptions.find({"userId": {"$in": user_ids}})
    subscriptions_map = {}
    async for sub in subscriptions_cursor:
        subscriptions_map[str(sub["userId"])] = sub
    
    result_users = []
    for user in users:
        user_object_id = user["_id"]
        user_id_str = str(user_object_id)
        
        # Get nested objects that may contain data
        business = user.get("business", {}) or {}
        profile_obj = user.get("profile", {}) or {}
        gst_obj = user.get("gst", {}) or {}
        subscription_obj = user.get("subscription", {}) or {}
        
        # Build profile - check multiple possible field locations
        # Priority: profile.businessName > business.name > business_name
        profile = {
            "businessName": (
                profile_obj.get("businessName") or 
                business.get("name") or 
                user.get("businessName") or 
                user.get("businessName")
            ),
            "phone": profile_obj.get("phone") or user.get("phone"),
            "city": profile_obj.get("city") or user.get("city"),
            "state": profile_obj.get("state") or user.get("state"),
            "pincode": profile_obj.get("pincode") or user.get("pincode"),
            "address": profile_obj.get("address") or user.get("address"),
        }
        
        # Build GST - check multiple possible field locations
        # Priority: gst.number > business.gst > gst_number
        gst = {
            "number": (
                gst_obj.get("number") or 
                business.get("gst") or 
                user.get("gstNumber") or
                user.get("gstNumber")
            ),
            "status": gst_obj.get("status") or user.get("gstStatus") or user.get("gstStatus"),
            "verified": gst_obj.get("verified") is True,
        }
        
        # Build response object - support both camelCase and snake_case field names
        user_response = {
            "id": user_id_str,
            "email": user.get("email"),
            "profile": profile,
            "gst": gst,
            "roles": user.get("roles", []),
            "isAdmin": user.get("isAdmin") or user.get("isAdmin", False),
            "isSeller": user.get("isSeller") or user.get("is_seller", False),
            "accountStatus": user.get("accountStatus") or user.get("accountStatus", "active"),
            "emailVerified": user.get("emailVerified") or user.get("emailVerified", False),
            "canLogin": user.get("canLogin") if user.get("canLogin") is not None else user.get("canLogin", True),
            "isActive": user.get("isActive") if user.get("isActive") is not None else user.get("isActive", True),
            "createdAt": (user.get("createdAt") or user.get("createdAt")).isoformat() if (user.get("createdAt") or user.get("createdAt")) else None,
            "updatedAt": (user.get("updatedAt") or user.get("updatedAt")).isoformat() if (user.get("updatedAt") or user.get("updatedAt")) else None,
            "deletedAt": (user.get("deletedAt") or user.get("deletedAt")).isoformat() if (user.get("deletedAt") or user.get("deletedAt")) else None,
        }
        
        # Add listing count - SSOT: sellerId is ObjectId
        user_response["listingCount"] = await db.sellerListings.count_documents({"sellerId": user_object_id})
        
        # Add subscription data
        sub = subscriptions_map.get(user_id_str)
        if sub:
            sub = calculate_subscription_fields(sub)
            user_response["subscriptionStatus"] = sub.get("status", "active")
            user_response["subscriptionPlan"] = sub.get("planName", "free")
            user_response["subscriptionEnd"] = sub.get("endDate").isoformat() if sub.get("endDate") else None
            user_response["daysRemaining"] = sub.get("daysRemaining", -1)
            user_response["isExpiringSoon"] = sub.get("isExpiringSoon", False)
        else:
            user_response["subscriptionStatus"] = "active"
            user_response["subscriptionPlan"] = "free"
            user_response["subscriptionEnd"] = None
            user_response["daysRemaining"] = -1
            user_response["isExpiringSoon"] = False
        
        result_users.append(user_response)
    
    response_data = {
        "users": result_users,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1
    }
    logger.info(f"[DATA INTEGRITY] /api/admin/users: total={total}, page={page}, pages={response_data['pages']}, result_count={len(result_users)}")
    
    return response_data

@api_router.patch("/admin/users/{user_id}/toggle-admin")
async def admin_toggle_admin_status(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    """Toggle admin status for a user (admin only)"""
    if str(admin["_id"]) == user_id:
        raise HTTPException(status_code=400, detail="Cannot modify your own admin status")
    
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    new_status = not user.get("isAdmin", False)
    
    await db.users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"isAdmin": new_status, "updatedAt": datetime.now(timezone.utc)}}
    )
    
    logger.info(f"Admin {admin['email']} toggled admin status for user {user_id}: isAdmin={new_status}")
    return {"message": f"Admin status {'granted' if new_status else 'revoked'}", "isAdmin": new_status}

@api_router.post("/admin/users/{user_id}/restore")
async def admin_restore_user(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    """Restore a deleted user account (admin only - bypasses 30-day limit)"""
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if user.get("accountStatus") != "deleted":
        raise HTTPException(status_code=400, detail="User account is not deleted")
    
    await db.users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {
            "accountStatus": "active",
            "isActive": True,
            "canLogin": True,
            "restoredAt": datetime.now(timezone.utc),
            "restoredBy": str(admin["_id"]),
            "updatedAt": datetime.now(timezone.utc)
        },
        "$unset": {"deletedAt": "", "deletionReason": ""}}
    )
    
    # SSOT: republish exactly the listings this account's deletion hid, through
    # the same idempotent helper the other restore paths use.
    await _republish_listings_after_account_restore(db, ObjectId(user_id))
    await _refresh_seller_city_counts(db, ObjectId(user_id))
    
    logger.info(f"Admin {admin['email']} restored user account: {user_id}")
    return {"message": "User account restored successfully"}


@api_router.get("/admin/users/{user_id}/detail")
async def admin_get_user_detail(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    """Get detailed user information (admin only)"""
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # SSOT: Get listing count using seller_listings with sellerId
    listing_count = await db.sellerListings.count_documents({"sellerId": ObjectId(user_id)})
    
    # Get nested objects that may contain data
    business = user.get("business", {}) or {}
    profile_obj = user.get("profile", {}) or {}
    gst_obj = user.get("gst", {}) or {}
    subscription_obj = user.get("subscription", {}) or {}
    
    # Build profile - check multiple possible field locations
    profile = {
        "businessName": (
            profile_obj.get("businessName") or 
            business.get("name") or 
            user.get("businessName") or 
            user.get("businessName")
        ),
        "phone": profile_obj.get("phone") or user.get("phone"),
        "city": profile_obj.get("city") or user.get("city"),
        "state": profile_obj.get("state") or user.get("state"),
        "pincode": profile_obj.get("pincode") or user.get("pincode"),
        "address": profile_obj.get("address") or user.get("address"),
    }
    
    # Build GST - check multiple possible field locations
    gst = {
        "number": (
            gst_obj.get("number") or 
            business.get("gst") or 
            user.get("gstNumber") or
            user.get("gstNumber")
        ),
        "status": gst_obj.get("status") or user.get("gstStatus") or user.get("gstStatus"),
        "verified": gst_obj.get("verified") is True,
    }
    
    # Build response - support both naming conventions
    return {
        "id": str(user["_id"]),
        "_id": str(user["_id"]),  # Legacy support
        "email": user.get("email"),
        "profile": profile,
        "gst": gst,
        # Legacy flat fields for backward compatibility
        "businessName": profile.get("businessName"),
        "business_name": profile.get("businessName"),  # For frontend compatibility
        "phone": profile.get("phone"),
        "city": profile.get("city"),
        "state": profile.get("state"),
        "pincode": profile.get("pincode"),
        "gstNumber": gst.get("number"),
        "gstStatus": gst.get("status"),
        "gst_status": gst.get("status"),  # For frontend compatibility
        # Boolean flags
        "isSeller": user.get("isSeller", False) or gst.get("status") == "verified",
        "isAdmin": user.get("isAdmin", False),
        "accountStatus": user.get("accountStatus", "active"),
        "createdAt": user.get("createdAt").isoformat() if user.get("createdAt") else None,
        "listingCount": listing_count,
        "roles": user.get("roles", []),
        "subscription": subscription_obj,
        # Badge type for UdyogConnect Choice/Trusted
        "badgeType": user.get("badgeType", "none"),
        # Business Tool Access level
        "businessToolAccess": user.get("businessToolAccess", "standard"),
    }


# === Admin: Business Tool Access Control ===
@api_router.put("/admin/users/{user_id}/business-tool-access")
async def admin_set_business_tool_access(
    user_id: str,
    body: dict,
    admin: dict = Depends(require_admin)
):
    """Set business tool access level for a user (admin only)"""
    level = body.get("businessToolAccess")
    if level not in ("none", "standard", "advanced"):
        raise HTTPException(status_code=400, detail="businessToolAccess must be 'none', 'standard', or 'advanced'")

    try:
        result = await db.users.update_one(
            {"_id": ObjectId(user_id)},
            {"$set": {"businessToolAccess": level, "updatedAt": datetime.now(timezone.utc)}}
        )
        if result.modified_count == 0:
            raise HTTPException(status_code=404, detail="User not found")
        return {"success": True, "message": f"Business tool access set to '{level}'"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# === Admin: Employee Management ===
@api_router.get("/admin/employees")
async def admin_list_employees(
    admin: dict = Depends(require_admin),
    search: str = Query("", description="Search by employee name/email or company name"),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
):
    """
    List all employees across all sellers with their seller/company info.
    Used by the Admin Employee Management UI.
    """
    skip_val = (page - 1) * limit

    # Build employee query
    emp_query: dict = {"companyOwnerId": {"$exists": True, "$ne": None}}

    if search:
        emp_query["$or"] = [
            {"name": {"$regex": search, "$options": "i"}},
            {"email": {"$regex": search, "$options": "i"}},
        ]

    total = await db.users.count_documents(emp_query)
    employees = await db.users.find(
        emp_query,
        projection={"firebaseUid": 0, "passwordHash": 0}
    ).sort("createdAt", -1).skip(skip_val).limit(limit).to_list(length=limit)

    results = []
    # Cache seller lookups
    seller_cache: dict = {}
    for emp in employees:
        owner_id = emp.get("companyOwnerId")
        if owner_id and str(owner_id) not in seller_cache:
            seller_doc = await db.users.find_one(
                {"_id": ObjectId(owner_id) if isinstance(owner_id, str) else owner_id},
                projection={"profile": 1, "email": 1, "companyName": 1, "gst": 1}
            )
            seller_cache[str(owner_id)] = seller_doc

        seller = seller_cache.get(str(owner_id), {}) if owner_id else {}

        results.append({
            "employeeId": str(emp["_id"]),
            "name": emp.get("name", ""),
            "email": emp.get("email", ""),
            "phone": emp.get("phone", ""),
            "status": "active" if emp.get("isActive", True) else "deactivated",
            "permissions": emp.get("permissions", {}),
            "createdAt": emp.get("createdAt").isoformat() if emp.get("createdAt") else None,
            "sellerId": str(owner_id) if owner_id else None,
            "sellerEmail": seller.get("email", "") if seller else "",
            "companyName": (seller.get("profile", {}) or {}).get("businessName", "") or seller.get("companyName", "") if seller else "",
        })

    # If search includes company name, also search via sellers
    if search and not results:
        sellers_match = await db.users.find(
            {"roles": "seller", "$or": [
                {"profile.businessName": {"$regex": search, "$options": "i"}},
                {"companyName": {"$regex": search, "$options": "i"}},
            ]},
            projection={"_id": 1}
        ).to_list(50)
        seller_ids = [s["_id"] for s in sellers_match]
        if seller_ids:
            emp_query2 = {"companyOwnerId": {"$in": seller_ids}}
            employees2 = await db.users.find(
                emp_query2,
                projection={"firebaseUid": 0, "passwordHash": 0}
            ).sort("createdAt", -1).skip(skip_val).limit(limit).to_list(length=limit)
            for emp in employees2:
                owner_id = emp.get("companyOwnerId")
                seller = seller_cache.get(str(owner_id))
                if not seller:
                    seller = await db.users.find_one(
                        {"_id": ObjectId(owner_id) if isinstance(owner_id, str) else owner_id},
                        projection={"profile": 1, "email": 1, "companyName": 1}
                    )
                results.append({
                    "employeeId": str(emp["_id"]),
                    "name": emp.get("name", ""),
                    "email": emp.get("email", ""),
                    "phone": emp.get("phone", ""),
                    "status": "active" if emp.get("isActive", True) else "deactivated",
                    "permissions": emp.get("permissions", {}),
                    "createdAt": emp.get("createdAt").isoformat() if emp.get("createdAt") else None,
                    "sellerId": str(owner_id) if owner_id else None,
                    "sellerEmail": seller.get("email", "") if seller else "",
                    "companyName": (seller.get("profile", {}) or {}).get("businessName", "") or seller.get("companyName", "") if seller else "",
                })
            total = len(results)

    # Get seller employee counts
    pipeline = [
        {"$match": {"companyOwnerId": {"$exists": True, "$ne": None}}},
        {"$group": {"_id": "$companyOwnerId", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 50}
    ]
    seller_counts = await db.users.aggregate(pipeline).to_list(50)
    top_sellers = []
    for sc in seller_counts:
        sid = sc["_id"]
        s = seller_cache.get(str(sid))
        if not s:
            s = await db.users.find_one(
                {"_id": ObjectId(sid) if isinstance(sid, str) else sid},
                projection={"profile": 1, "email": 1, "companyName": 1}
            )
        top_sellers.append({
            "sellerId": str(sid),
            "companyName": (s.get("profile", {}) or {}).get("businessName", "") or s.get("companyName", "") if s else "",
            "email": s.get("email", "") if s else "",
            "employeeCount": sc["count"],
        })

    total_employees = await db.users.count_documents({"companyOwnerId": {"$exists": True, "$ne": None}})
    total_active = await db.users.count_documents({"companyOwnerId": {"$exists": True, "$ne": None}, "isActive": True})

    return {
        "employees": results,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1,
        "stats": {
            "totalEmployees": total_employees,
            "activeEmployees": total_active,
            "totalSellersWithEmployees": len(seller_counts),
        },
        "topSellers": top_sellers,
    }


@api_router.delete("/admin/employees/{employee_id}")
async def admin_delete_employee(
    employee_id: str,
    admin: dict = Depends(require_admin)
):
    """Admin: Delete/unlink an employee from their company."""
    try:
        emp_oid = ObjectId(employee_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid employee ID")

    emp = await db.users.find_one({"_id": emp_oid})
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")

    owner_id = emp.get("companyOwnerId")
    if not owner_id:
        raise HTTPException(status_code=400, detail="User is not an employee")

    now = datetime.now(timezone.utc)

    # Remove employee link
    await db.users.update_one(
        {"_id": emp_oid},
        {"$set": {
            "companyOwnerId": None,
            "isActive": False,
            "permissions": {},
            "updatedAt": now,
            "removedByAdmin": True,
            "adminRemovalDate": now,
        }}
    )

    # Log audit
    await db.admin_audit_log.insert_one({
        "action": "delete_employee",
        "targetUserId": emp_oid,
        "targetEmail": emp.get("email"),
        "sellerId": owner_id,
        "adminId": ObjectId(admin["_id"]) if isinstance(admin["_id"], str) else admin["_id"],
        "timestamp": now,
    })

    logger.info(f"[ADMIN] Employee {employee_id} removed by admin {admin.get('email')}")

    return {"message": "Employee removed successfully", "employeeId": employee_id}


# === Admin: List Sellers with Subscription + Effective Limits ===
@api_router.get("/admin/subscription/sellers")
async def admin_list_sellers_with_limits(
    admin: dict = Depends(require_admin),
    search: str = Query("", description="Search by company name or email"),
    plan_filter: str = Query("", description="Filter by plan: free,standard,pro,enterprise"),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
):
    """
    List all sellers with their subscription status, plan, effective limits, and overrides.
    Used by the Admin Subscription Management UI.
    """
    from config.plan_features import PLAN_CONFIG

    query = {"roles": "seller"}

    if search:
        query["$or"] = [
            {"companyName": {"$regex": search, "$options": "i"}},
            {"email": {"$regex": search, "$options": "i"}},
            {"name": {"$regex": search, "$options": "i"}},
        ]

    skip_val = (page - 1) * limit
    total = await db.users.count_documents(query)
    users = await db.users.find(
        query,
        projection={"firebaseUid": 0, "passwordHash": 0}
    ).sort("createdAt", -1).skip(skip_val).limit(limit).to_list(length=limit)

    results = []
    for u in users:
        user_oid = u["_id"]

        # Get subscription doc
        sub = await db.subscriptions.find_one({"userId": user_oid})

        plan_name = sub.get("planName", "free") if sub else "free"
        status = sub.get("status", "free") if sub else "free"
        overrides = sub.get("overrides", {}) if sub else {}
        end_date = sub.get("endDate") if sub else None

        # Resolve effective plan (fallback for unknown plans)
        effective_plan = plan_name if plan_name in PLAN_CONFIG else "free"

        # Check expiry
        is_expired = status in ("expired", "cancelled", "suspended")
        if not is_expired and end_date and effective_plan != "free":
            aware_end = end_date.replace(tzinfo=timezone.utc) if end_date.tzinfo is None else end_date
            if aware_end < datetime.now(timezone.utc):
                is_expired = True
                status = "expired"

        # Get default limits + merge overrides
        default_limits = dict(PLAN_CONFIG.get(effective_plan, PLAN_CONFIG["free"]))
        effective_limits = {**default_limits}
        if overrides:
            for key, val in overrides.items():
                if key in effective_limits:
                    effective_limits[key] = val

        # Count current usage
        panel_count = await db.panels.count_documents({"sellerId": str(user_oid)})
        # SSOT: automation_rules stores `sellerId` as BSON ObjectId (sole writer:
        # routers/automation_router.py create_rule). `seller_id` is never written.
        rule_count = await db.automation_rules.count_documents({"sellerId": user_oid})

        results.append({
            "userId": str(user_oid),
            "email": u.get("email", ""),
            "name": u.get("name", ""),
            "companyName": u.get("companyName", u.get("gst", {}).get("legalName", "")),
            "plan": plan_name,
            "effectivePlan": effective_plan,
            "status": status,
            "isExpired": is_expired,
            "endDate": end_date.isoformat() if end_date else None,
            "overrides": overrides,
            "defaultLimits": {k: v for k, v in PLAN_CONFIG.get(effective_plan, PLAN_CONFIG["free"]).items() if k != "label"},
            "effectiveLimits": {k: v for k, v in effective_limits.items() if k != "label"},
            "usage": {
                "panels": panel_count,
                "rules": rule_count,
            },
        })

    # Optionally filter by plan
    if plan_filter:
        results = [r for r in results if r["plan"] == plan_filter]

    return {
        "sellers": results,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1,
        "planOptions": list(PLAN_CONFIG.keys()),
    }



# === Admin: Subscription Override (Per-Seller Custom Limits) ===
@api_router.post("/admin/subscription/override")
async def admin_set_subscription_override(
    body: dict,
    admin: dict = Depends(require_admin)
):
    """
    Set per-seller limit overrides on their subscription.
    Overrides take priority over default PLAN_CONFIG limits.

    Payload:
        {
            "userId": "...",
            "overrides": {
                "maxPanels": 30,
                "maxRules": 150,
                "export": true
            }
        }
    """
    from config.plan_features import PLAN_CONFIG

    user_id = body.get("userId")
    overrides = body.get("overrides")

    if not user_id:
        raise HTTPException(status_code=400, detail="userId is required")
    if not overrides or not isinstance(overrides, dict):
        raise HTTPException(status_code=400, detail="overrides must be a non-empty dict")

    # Validate override keys — only allow known limit keys
    allowed_keys = set()
    for plan_conf in PLAN_CONFIG.values():
        allowed_keys.update(plan_conf.keys())
    allowed_keys.discard("label")

    invalid_keys = set(overrides.keys()) - allowed_keys
    if invalid_keys:
        raise HTTPException(status_code=400, detail=f"Invalid override keys: {list(invalid_keys)}. Allowed: {sorted(allowed_keys)}")

    # Validate types
    for key, value in overrides.items():
        sample = PLAN_CONFIG["free"].get(key)
        if isinstance(sample, bool) and not isinstance(value, bool):
            raise HTTPException(status_code=400, detail=f"Override '{key}' must be a boolean")
        if isinstance(sample, int) and not isinstance(value, (int, float)):
            raise HTTPException(status_code=400, detail=f"Override '{key}' must be a number")

    try:
        user_oid = ObjectId(user_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid userId")

    # Verify user exists
    user_doc = await db.users.find_one({"_id": user_oid})
    if not user_doc:
        raise HTTPException(status_code=404, detail="User not found")

    now = datetime.now(timezone.utc)

    # Upsert subscription with overrides
    result = await db.subscriptions.update_one(
        {"userId": user_oid},
        {"$set": {"overrides": overrides, "updatedAt": now}},
    )

    if result.matched_count == 0:
        # No subscription exists yet — create one with free plan + overrides
        await db.subscriptions.insert_one({
            "userId": user_oid,
            "planName": "free",
            "status": "free",
            "overrides": overrides,
            "startDate": now,
            "endDate": None,
            "createdAt": now,
            "updatedAt": now,
        })

    # Log the admin action
    await db.admin_audit_log.insert_one({
        "action": "subscription_override",
        "targetUserId": user_oid,
        "adminId": ObjectId(admin["_id"]) if isinstance(admin["_id"], str) else admin["_id"],
        "overrides": overrides,
        "timestamp": now,
    })

    logger.info(f"[ADMIN] Override set for user {user_id} by admin {admin.get('email')}: {overrides}")

    return {
        "message": "Subscription overrides applied",
        "userId": user_id,
        "overrides": overrides,
    }


@api_router.get("/admin/subscription/override/{user_id}")
async def admin_get_subscription_override(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    """Get current overrides for a user's subscription."""
    try:
        user_oid = ObjectId(user_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid userId")

    sub = await db.subscriptions.find_one({"userId": user_oid})
    if not sub:
        return {"userId": user_id, "overrides": {}, "planName": "free"}

    return {
        "userId": user_id,
        "overrides": sub.get("overrides", {}),
        "planName": sub.get("planName", "free"),
    }


@api_router.delete("/admin/subscription/override/{user_id}")
async def admin_clear_subscription_override(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    """Clear all overrides for a user — revert to plan defaults."""
    try:
        user_oid = ObjectId(user_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid userId")

    result = await db.subscriptions.update_one(
        {"userId": user_oid},
        {"$set": {"overrides": {}, "updatedAt": datetime.now(timezone.utc)}}
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="No subscription found for user")

    logger.info(f"[ADMIN] Overrides cleared for user {user_id} by admin {admin.get('email')}")
    return {"message": "Overrides cleared", "userId": user_id}



# === Admin Subscription Management ===
# 
# SINGLE SOURCE OF TRUTH: Subscription stored in users.subscription object
# Schema: { plan: "free"|"trial"|"pro", start_date, end_date, inquiry_limit, active }
# NEVER store inquiries_used - always calculate from inquiries collection
#

class SubscriptionUpdateNew(BaseModel):
    """Update seller subscription - Single Source of Truth schema"""
    plan: str = Field(..., description="free, standard, pro, or enterprise")
    endDate: Optional[datetime] = Field(None, description="When subscription ends (required for paid plans)")
    note: Optional[str] = Field(None, max_length=500)
    
    model_config = {"populate_by_name": True}
    
    @field_validator('plan')
    @classmethod
    def validate_plan(cls, v):
        if v not in ["free", "standard", "pro", "enterprise"]:
            raise ValueError("Plan must be: free, standard, pro, or enterprise")
        return v

@api_router.patch("/admin/users/{user_id}/subscription")
async def admin_update_subscription(
    user_id: str,
    data: SubscriptionUpdateNew,
    admin: dict = Depends(require_admin)
):
    """
    Update seller subscription status (admin only).
    
    SINGLE SOURCE OF TRUTH: Uses users.subscription object.
    
    Plans:
    - free: 5 accepted inquiries per month, no expiration
    - trial: Unlimited inquiries, 90 days, cannot renew
    - pro: Unlimited inquiries, renewable, ₹999/quarter
    
    NEVER store inquiries_used - always calculate from inquiries collection.
    """
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    now = datetime.now(timezone.utc)
    plan_config = SUBSCRIPTION_PLANS.get(data.plan, {})
    
    # Build subscription object - SINGLE SOURCE OF TRUTH
    new_subscription = {
        "plan": data.plan,
        "startDate": now,
        "inquiryLimit": plan_config.get("inquiryLimit", 5),
        "active": True
    }
    
    # Set end_date based on plan
    if data.plan == "free":
        new_subscription["endDate"] = None
        new_subscription["active"] = True
    elif data.plan == "trial":
        # Trial is 90 days, cannot be renewed if user had trial before
        if user.get("subscription", {}).get("plan") == "trial":
            raise HTTPException(status_code=400, detail="Trial cannot be renewed. User already had a trial.")
        new_subscription["endDate"] = data.endDate or (now + timedelta(days=90))
    elif data.plan == "pro":
        # Pro requires endDate (quarterly by default)
        new_subscription["endDate"] = data.endDate or (now + timedelta(days=90))
    
    # Prepare update
    update_query = {
        "$set": {
            "subscription": new_subscription,
            "subscriptionUpdatedAt": now,
            "subscriptionUpdatedBy": str(admin["_id"]),
            # Legacy fields for backward compatibility
            "subscriptionStatus": "paid" if data.plan == "pro" else data.plan,
            "subscriptionPlan": plan_config.get("name", data.plan.title()),
            "subscriptionEndDate": new_subscription.get("endDate")
        }
    }
    
    if data.note:
        update_query["$set"]["subscriptionNote"] = data.note
    
    await db.users.update_one({"_id": ObjectId(user_id)}, update_query)
    
    # SSOT: Log subscription history with ObjectId foreign keys
    await db.subscriptionHistory.insert_one({
        "user_id": ObjectId(user_id),  # SSOT: Store as ObjectId
        "action": "admin_update",
        "oldSubscription": user.get("subscription"),
        "newSubscription": new_subscription,
        "admin_id": ObjectId(admin["_id"]) if isinstance(admin["_id"], str) else admin["_id"],  # SSOT: Store as ObjectId
        "adminEmail": admin.get("email"),
        "note": data.note,
        "createdAt": now
    })
    
    logger.info(f"Admin {admin['email']} updated subscription for user {user_id}: plan={data.plan}")
    
    return {
        "message": "Subscription updated successfully",
        "user_id": user_id,
        "subscription": {
            "plan": data.plan,
            "startDate": now.isoformat(),
            "endDate": new_subscription.get("endDate").isoformat() if new_subscription.get("endDate") else None,
            "inquiryLimit": new_subscription.get("inquiryLimit"),
            "active": new_subscription.get("active")
        }
    }

@api_router.get("/admin/subscriptions")
async def admin_list_subscriptions(
    admin: dict = Depends(require_admin),
    status: Optional[str] = None,  # free, trial, paid
    expiring_soon: bool = Query(False, description="Show subscriptions expiring in 7 days"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """List all seller subscriptions (admin only)"""
    # SSOT: Use roles array and gst schema
    query = {
        "roles": "seller",
        "gst.status": "verified"
    }
    
    if status:
        query["subscriptionStatus"] = status
    
    if expiring_soon:
        now = datetime.now(timezone.utc)
        week_later = now + timedelta(days=7)
        query["subscriptionStatus"] = "paid"
        query["subscriptionEndDate"] = {"$lte": week_later, "$gt": now}
    
    skip = (page - 1) * limit
    total = await db.users.count_documents(query)
    users = await db.users.find(
        query,
        projection={
            "firebaseUid": 0,
            "passwordHash": 0
        }
    ).skip(skip).limit(limit).to_list(length=limit)
    
    result = []
    for user in users:
        # Store ObjectId for queries before serializing
        user_oid = user["_id"]
        
        # SSOT: Use ObjectId for seller_listings query
        listing_count = await db.sellerListings.count_documents({
            "sellerId": user_oid,  # SSOT: sellerId is ObjectId
            "status": "active"
        })
        
        # SSOT: Use ObjectId for inquiries query
        now = datetime.now(timezone.utc)
        month_start = datetime(now.year, now.month, 1)
        inquiries_count = await db.inquiries.count_documents({
            "sellerId": user_oid,  # SSOT: seller_id is ObjectId
            "status": "accepted",
            "acceptedAt": {"$gte": month_start}
        })
        
        # CRITICAL: Serialize entire user document to convert all ObjectIds
        serialized_user = serialize_mongo_doc(user)
        serialized_user["listingCount"] = listing_count
        serialized_user["inquiries_accepted_this_month"] = inquiries_count
        
        result.append(serialized_user)
    
    # DATA INTEGRITY LOG: Verify response structure
    response_data = {
        "subscriptions": result,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1
    }
    logger.info(f"[DATA INTEGRITY] /api/admin/user/subscriptions: total={total}, page={page}, pages={response_data['pages']}, result_count={len(result)}")
    
    return response_data


# ================== SUBSCRIPTION MANAGEMENT SYSTEM ==================
#
# SINGLE SOURCE OF TRUTH: Dedicated `subscriptions` collection
# 
# Schema:
# {
#   user_id: string,
#   plan_name: string (free/trial/pro),
#   duration_days: number,
#   start_date: timestamp,
#   end_date: timestamp,
#   status: "active" | "expired" | "suspended",
#   days_remaining: number (calculated),
#   is_expiring_soon: boolean (calculated),
#   last_updated_by: admin_id,
#   updated_at: timestamp,
#   notes: string
# }
#

class SubscriptionStatus(str, Enum):
    """Valid subscription statuses"""
    ACTIVE = "active"
    EXPIRED = "expired"
    SUSPENDED = "suspended"

class SubscriptionCreate(BaseModel):
    """SSOT: All fields use camelCase - Create/Activate subscription"""
    planName: str = Field(..., description="free, trial, or pro")
    startDate: datetime = Field(..., description="When subscription starts")
    durationDays: Optional[int] = Field(None, description="Duration in days (auto-set based on plan if not provided)")
    notes: Optional[str] = Field(None, max_length=500)
    
    @field_validator('planName')
    @classmethod
    def validate_plan(cls, v):
        if v not in ["free", "standard", "pro", "enterprise"]:
            raise ValueError("Plan must be: free, standard, pro, or enterprise")
        return v

class SubscriptionExtend(BaseModel):
    """SSOT: All fields use camelCase - Extend subscription by X days"""
    extendDays: int = Field(..., ge=1, le=365, description="Days to extend")
    notes: Optional[str] = Field(None, max_length=500)

class SubscriptionSuspend(BaseModel):
    """Suspend subscription"""
    reason: str = Field(..., max_length=500)


def calculate_subscription_fields(subscription: dict) -> dict:
    """
    Calculate derived fields for a subscription.
    ALWAYS called before returning subscription data.
    
    Returns updated subscription with:
    - daysRemaining
    - isExpiringSoon
    - status (may be updated to 'expired' if endDate passed)
    """
    from datetime import timezone
    now = datetime.now(timezone.utc)
    
    # Handle free plan (no expiration)
    if subscription.get("planName") == "free":
        subscription["daysRemaining"] = -1  # -1 = unlimited/no expiration
        subscription["isExpiringSoon"] = False
        subscription["status"] = "active"
        return subscription
    
    # For trial/pro, check expiration
    end_date = subscription.get("endDate")
    current_status = subscription.get("status", "active")
    
    if not end_date:
        subscription["daysRemaining"] = 0
        subscription["isExpiringSoon"] = False
        subscription["status"] = "expired"
        return subscription
    
    # Ensure end_date is datetime and timezone-aware
    if isinstance(end_date, str):
        end_date = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
    elif end_date.tzinfo is None:
        # Make naive datetime timezone-aware (assume UTC)
        end_date = end_date.replace(tzinfo=timezone.utc)
    
    # Calculate days remaining
    delta = end_date - now
    days_remaining = max(0, delta.days)
    subscription["daysRemaining"] = days_remaining
    
    # Check if expiring soon (within 10 days)
    subscription["isExpiringSoon"] = 0 < days_remaining <= 10 and current_status == "active"
    
    # Auto-expire if past end_date
    if now > end_date and current_status == "active":
        subscription["status"] = "expired"
    
    return subscription


async def get_or_create_subscription(user_id: str) -> dict:
    """
    Get existing subscription or create default free subscription.
    ALWAYS returns calculated fields.
    
    SSOT POLICY: 
    1. Check subscriptions collection first (new SSOT)
    2. If not found, check users.subscription field (legacy)
    3. If legacy exists, migrate it to subscriptions collection
    4. If neither exists, create default free subscription
    """
    # SSOT: Convert user_id to ObjectId for query
    user_oid = ObjectId(user_id) if isinstance(user_id, str) else user_id
    
    # First check subscriptions collection (new SSOT)
    subscription = await db.subscriptions.find_one({"user_id": user_oid})
    
    if not subscription:
        # Check if user has legacy subscription in users collection
        user = await db.users.find_one({"_id": user_oid})
        legacy_sub = user.get("subscription") if user else None
        
        if legacy_sub and legacy_sub.get("plan") and legacy_sub.get("plan") != "free":
            # Migrate legacy subscription to subscriptions collection
            now = datetime.now(timezone.utc)
            
            # Parse dates from legacy format
            start_date = legacy_sub.get("startDate")
            end_date = legacy_sub.get("endDate")
            
            # Convert string dates to datetime if needed
            if isinstance(start_date, str):
                try:
                    start_date = datetime.fromisoformat(start_date.replace('Z', '+00:00'))
                except:
                    start_date = now
            
            if isinstance(end_date, str):
                try:
                    end_date = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
                except:
                    end_date = None
            
            # Calculate duration days from dates
            duration_days = 0
            if start_date and end_date:
                duration_days = (end_date - start_date).days
            
            subscription = {
                "user_id": user_oid,
                "planName": legacy_sub.get("plan", "free"),
                "durationDays": duration_days,
                "startDate": start_date or now,
                "endDate": end_date,
                "status": "active" if legacy_sub.get("active", True) else "expired",
                "lastUpdatedBy": "migration",
                "updatedAt": now,
                "notes": "Migrated from users.subscription",
                "createdAt": now,
                "enquiryLimit": legacy_sub.get("inquiryLimit", -1)
            }
            
            # Insert migrated subscription
            await db.subscriptions.insert_one(subscription)
            subscription = await db.subscriptions.find_one({"user_id": user_oid})
            logger.info(f"[SUBSCRIPTION] Migrated legacy subscription for user {user_id}: {legacy_sub.get('plan')}")
        else:
            # Create default free subscription with ObjectId user_id
            now = datetime.now(timezone.utc)
            subscription = {
                "user_id": user_oid,  # SSOT: Store as ObjectId
                "planName": "free",
                "durationDays": 0,
                "startDate": now,
                "endDate": None,
                "status": "active",
                "lastUpdatedBy": "system",
                "updatedAt": now,
                "notes": "Default free plan",
                "createdAt": now
            }
            await db.subscriptions.insert_one(subscription)
            subscription = await db.subscriptions.find_one({"user_id": user_oid})
    
    # Calculate derived fields
    subscription = calculate_subscription_fields(subscription)
    
    # Update status in DB if it changed
    if subscription.get("status") == "expired":
        await db.subscriptions.update_one(
            {"user_id": user_oid},
            {"$set": {"status": "expired", "updatedAt": datetime.now(timezone.utc)}}
        )
    
    return subscription


@api_router.get("/admin/subscriptions/manage/{user_id}")
async def admin_get_subscription(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    """
    Get subscription details for a user.
    Returns calculated fields (days_remaining, is_expiring_soon, etc.)
    """
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    subscription = await get_or_create_subscription(user_id)
    
    # CRITICAL: Serialize the entire document to convert all ObjectIds
    serialized_subscription = serialize_mongo_doc(subscription)
    
    return {
        "subscription": serialized_subscription,
        "user": {
            "id": str(user["_id"]),
            "businessName": user.get("businessName"),
            "email": user.get("email"),
            "isSeller": user.get("isSeller", False)
        }
    }


@api_router.post("/admin/subscriptions/activate/{user_id}")
async def admin_activate_subscription(
    user_id: str,
    data: SubscriptionCreate,
    admin: dict = Depends(require_admin)
):
    """
    Activate or update subscription with admin-set start date.
    
    UNIFIED SUBSCRIPTION ENGINE:
    - Uses activate_or_extend() for all activation logic
    - Properly extends existing subscriptions
    - Records activation source as "admin"
    - Maintains history
    """
    try:
        from services.subscription_engine import SubscriptionEngine
        
        user_oid = ObjectId(user_id)

        user = await db.users.find_one({"_id": user_oid})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        now = datetime.now(timezone.utc)
        
        # Determine duration
        if data.durationDays:
            duration_days = data.durationDays
        elif data.planName in ("standard", "pro", "enterprise"):
            duration_days = 90
        else:
            duration_days = 0

        # Use unified subscription engine
        engine = SubscriptionEngine(db)
        result = await engine.activate_or_extend(
            user_id=user_oid,
            plan_name=data.planName,
            duration_days=duration_days,
            source="admin",
            activated_by=ObjectId(admin["_id"]) if isinstance(admin["_id"], str) else admin["_id"],
            notes=data.notes
        )
        
        subscription_doc = result["subscription"]
        
        # Legacy: Update users.subscription for backwards compatibility
        end_date = subscription_doc.get("endDate")
        legacy_subscription = {
            "plan": data.planName,
            "startDate": subscription_doc.get("startDate", now),
            "endDate": end_date,
            "inquiryLimit": subscription_doc.get("enquiryLimit", -1),
            "active": True
        }

        await db.users.update_one(
            {"_id": user_oid},
            {"$set": {
                "subscription": legacy_subscription,
                "subscriptionUpdatedAt": now,
                "subscriptionUpdatedBy": str(admin["_id"]),
                "subscriptionStatus": "active",
                "subscriptionType": "paid" if data.planName in ("standard", "pro", "enterprise") else "free",
                "plan": data.planName,
            }}
        )

        subscription_doc = calculate_subscription_fields(subscription_doc)

        logger.info(f"[SUBSCRIPTION] Admin {admin['email']} {result['action']} {data.planName} for user {user_id}")

        # ── Sales Tracking: Create order if user was referred & plan is paid ──
        try:
            if hasattr(referral_router, 'create_order_on_activation'):
                await referral_router.create_order_on_activation(user_id, data.planName)
        except Exception as order_err:
            logger.warning(f"[SUBSCRIPTION] Order creation hook failed (non-blocking): {order_err}")

        return {
            "message": f"Subscription {result['action']} successfully",
            "subscription": {
                "userId": user_id,
                "planName": subscription_doc.get("planName"),
                "startDate": subscription_doc.get("startDate").isoformat() if subscription_doc.get("startDate") else None,
                "endDate": subscription_doc.get("endDate").isoformat() if subscription_doc.get("endDate") else None,
                "durationDays": subscription_doc.get("durationDays"),
                "daysRemaining": subscription_doc.get("daysRemaining"),
                "isExpiringSoon": subscription_doc.get("isExpiringSoon"),
                "status": subscription_doc.get("status", "active"),
                "action": result["action"],
                "activationSource": "admin"
            }
        }

    except Exception as e:
        logger.error(f"[SUBSCRIPTION ERROR] {str(e)}")
        raise HTTPException(status_code=500, detail="Subscription activation failed")
                

@api_router.post("/admin/subscriptions/extend/{user_id}")
async def admin_extend_subscription(
    user_id: str,
    data: SubscriptionExtend,
    admin: dict = Depends(require_admin)
):
    user_oid = ObjectId(user_id)

    subscription = await db.subscriptions.find_one({"userId": user_oid})
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found. Activate first.")

    if subscription.get("planName") == "free":
        raise HTTPException(status_code=400, detail="Cannot extend free plan.")

    now = datetime.now(timezone.utc)
    old_end_date = subscription.get("endDate")

    if not old_end_date or now > old_end_date:
        new_end_date = now + timedelta(days=data.extendDays)
    else:
        new_end_date = old_end_date + timedelta(days=data.extendDays)

    new_duration = subscription.get("durationDays", 0) + data.extendDays

    await db.subscriptions.update_one(
        {"userId": user_oid},
        {"$set": {
            "endDate": new_end_date,
            "durationDays": new_duration,
            "status": "active",
            "lastUpdatedBy": str(admin["_id"]),
            "updatedAt": now
        }}
    )

    return {
        "message": f"Subscription extended by {data.extendDays} days",
        "subscription": {
            "userId": user_id,
            "newEndDate": new_end_date.isoformat(),
            "status": "active"
        }
    }

@api_router.post("/admin/subscriptions/suspend/{user_id}")
async def admin_suspend_subscription(
    user_id: str,
    data: SubscriptionSuspend,
    admin: dict = Depends(require_admin)
):
    user_oid = ObjectId(user_id)

    subscription = await db.subscriptions.find_one({"userId": user_oid})
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")

    now = datetime.now(timezone.utc)

    await db.subscriptions.update_one(
        {"userId": user_oid},
        {"$set": {
            "status": "suspended",
            "suspendedAt": now,
            "suspendedReason": data.reason,
            "updatedAt": now
        }}
    )

    return {
        "message": "Subscription suspended",
        "subscription": {
            "userId": user_id,
            "status": "suspended"
        }
    }

@api_router.post("/admin/subscriptions/reactivate/{user_id}")
async def admin_reactivate_subscription(
    user_id: str,
    admin: dict = Depends(require_admin)
):
    user_oid = ObjectId(user_id)

    subscription = await db.subscriptions.find_one({"userId": user_oid})
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found")

    now = datetime.now(timezone.utc)
    end_date = subscription.get("endDate")

    new_status = "active"
    if end_date and now > end_date:
        new_status = "expired"

    await db.subscriptions.update_one(
        {"userId": user_oid},
        {"$set": {
            "status": new_status,
            "updatedAt": now
        }}
    )

    return {
        "message": f"Subscription reactivated ({new_status})",
        "subscription": {
            "userId": user_id,
            "status": new_status
        }
    }

@api_router.post("/admin/subscriptions/run-expiry-check")
async def admin_run_expiry_check(admin: dict = Depends(require_admin)):
    """
    Manual trigger for expiry check (normally run by cron).
    Updates all expired subscriptions.
    """
    now = datetime.now(timezone.utc)
    
    # Find all active subscriptions past their end_date
    result = await db.subscriptions.update_many(
        {
            "status": "active",
            "planName": {"$in": ["trial", "pro"]},
            "endDate": {"$lt": now}
        },
        {
            "$set": {
                "status": "expired",
                "expiredAt": now,
                "updatedAt": now,
                "lastUpdatedBy": "system_cron"
            }
        }
    )
    
    # Also update legacy subscriptions
    await db.users.update_many(
        {
            "subscription.active": True,
            "subscription.plan": {"$in": ["trial", "pro"]},
            "subscription.end_date": {"$lt": now}
        },
        {
            "$set": {
                "subscription.active": False,
                "subscriptionUpdatedAt": now
            }
        }
    )
    
    logger.info(f"[SUBSCRIPTION CRON] Expired {result.modified_count} subscriptions")
    
    return {
        "message": "Expiry check complete",
        "expiredCount": result.modified_count,
        "checkedAt": now.isoformat()
    }


@api_router.get("/admin/subscriptions/expiring")
async def admin_get_expiring_subscriptions(
    admin: dict = Depends(require_admin),
    days: int = Query(10, ge=1, le=30, description="Days until expiration")
):
    """
    Get list of subscriptions expiring within X days.
    Useful for proactive renewal outreach.
    """
    now = datetime.now(timezone.utc)
    future_date = now + timedelta(days=days)
    
    expiring = await db.subscriptions.find({
        "status": "active",
        "planName": {"$in": ["trial", "pro"]},
        "endDate": {"$gte": now, "$lte": future_date}
    }).to_list(100)
    
    # Enrich with user data and calculate fields
    result = []
    for sub in expiring:
        sub = calculate_subscription_fields(sub)
        
        # CRITICAL: Serialize entire subscription document
        serialized_sub = serialize_mongo_doc(sub)
        
        # Get user_id for lookup (handle both string and ObjectId)
        user_id = sub.get("user_id")
        if isinstance(user_id, str):
            try:
                user_oid = ObjectId(user_id)
            except:
                user_oid = None
        else:
            user_oid = user_id
        
        user = None
        if user_oid:
            user = await db.users.find_one(
                {"_id": user_oid},
                projection={"businessName": 1, "email": 1, "phone": 1}
            )
        
        serialized_sub["user"] = {
            "id": serialized_sub.get("user_id"),
            "businessName": user.get("businessName") if user else None,
            "email": user.get("email") if user else None,
            "phone": user.get("phone") if user else None
        }
        result.append(serialized_sub)
    
    return {
        "expiring_within_days": days,
        "count": len(result),
        "subscriptions": result
    }


# === Seller Subscription Endpoint (Updated) ===

@api_router.get("/seller/subscription/status")
async def seller_get_subscription_status(user: dict = Depends(get_current_user)):
    """
    Get seller's subscription status from dedicated subscriptions collection.
    
    SINGLE SOURCE OF TRUTH: subscriptions collection via subscription_service
    
    Returns:
    - All subscription fields
    - Calculated: days_remaining, is_expiring_soon
    - Feature access flags
    """
    from services.subscription_service import get_subscription_status_for_seller
    
    user_oid = user["_id"] if isinstance(user["_id"], ObjectId) else ObjectId(user["_id"])
    
    # Use the centralized subscription service (SSOT)
    status_data = await get_subscription_status_for_seller(db, user_oid)
    
    # Get subscription info
    sub_info = status_data["subscription"]
    usage_info = status_data["usage"]
    
    plan = sub_info["planName"]
    is_active = sub_info["status"] == "active"
    is_unlimited = sub_info["isUnlimited"]
    
    # Calculate next reset
    now = datetime.now(timezone.utc)
    if now.month == 12:
        next_month = datetime(now.year + 1, 1, 1)
    else:
        next_month = datetime(now.year, now.month + 1, 1)
    
    return {
        "subscription": {
            "planName": plan,
            "status": sub_info["status"],
            "startDate": None,  # Not stored in new service
            "endDate": sub_info.get("endDate"),
            "daysRemaining": sub_info["daysRemaining"],
            "isExpiringSoon": sub_info["isExpiringSoon"],
            "isActive": is_active
        },
        "usage": {
            "accepted_this_month": usage_info["used"],
            "monthlyLimit": usage_info["limit"],
            "remaining": usage_info["remaining"],
            "limitReached": usage_info["remaining"] == 0 and not is_unlimited,
            "resetsOn": usage_info["resetsOn"] or next_month.strftime("%B 1, %Y")
        },
        "features": {
            "can_accept_inquiries": is_active or plan == "free",  # Free users can still accept up to limit
            "unlimitedInquiries": is_unlimited,
            "verifiedBadge": plan == "pro" and is_active,
            "prioritySupport": plan == "pro" and is_active,
            "analyticsAccess": plan == "pro" and is_active
        },
        "show_expiry_warning": sub_info["isExpiringSoon"],
        "show_upgrade_cta": status_data.get("showUpgradeCta", plan == "free")
    }


# ================== ADMIN INQUIRIES ENDPOINT ==================
# 
# SINGLE SOURCE OF TRUTH: All lead/inquiry data comes from `inquiries` collection
# This replaces any old endpoint that pulled from other sources
#

@api_router.get("/admin/inquiries")
async def admin_get_inquiries(
    admin: dict = Depends(require_admin),
    status: Optional[str] = Query(None, description="Filter by status: pending, accepted, rejected, reported"),
    seller_id: Optional[str] = Query(None, description="Filter by seller"),
    buyer_id: Optional[str] = Query(None, description="Filter by buyer"),
    category: Optional[str] = Query(None, description="Filter by category name"),
    date_from: Optional[str] = Query(None, description="Filter from date (ISO format)"),
    date_to: Optional[str] = Query(None, description="Filter to date (ISO format)"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100)
):
    """
    Admin endpoint to view all inquiries/leads.
    
    SINGLE SOURCE OF TRUTH: All data comes from the `inquiries` collection.
    
    Returns:
    - Buyer info
    - Seller info
    - Product info
    - Category
    - Status
    - Created date
    - Seller subscription plan at time of acceptance
    """
    query = {}
    
    if status:
        query["status"] = status
    # CRITICAL FIX: Convert string IDs to ObjectId for proper MongoDB matching
    if seller_id:
        try:
            query["sellerId"] = ObjectId(seller_id)
        except Exception:
            query["sellerId"] = seller_id  # Fallback to string if invalid
    if buyer_id:
        try:
            query["buyerId"] = ObjectId(buyer_id)
        except Exception:
            query["buyerId"] = buyer_id  # Fallback to string if invalid
    
    # Date range filtering
    if date_from or date_to:
        query["createdAt"] = {}
        if date_from:
            try:
                query["createdAt"]["$gte"] = datetime.fromisoformat(date_from.replace('Z', '+00:00'))
            except:
                pass
        if date_to:
            try:
                query["createdAt"]["$lte"] = datetime.fromisoformat(date_to.replace('Z', '+00:00'))
            except:
                pass
    
    skip = (page - 1) * limit
    
    # Get inquiries
    inquiries = await db.inquiries.find(query).sort("createdAt", -1).skip(skip).limit(limit).to_list(limit)
    total = await db.inquiries.count_documents(query)
    
    result = []
    for inq in inquiries:
        inq_id = str(inq["_id"])
        
        # Get IDs - support both camelCase (new) and snake_case (legacy)
        seller_id_val = inq.get("sellerId")
        buyer_id_val = inq.get("buyerId")
        listing_id_val = inq.get("listingId")
        product_id_val = inq.get("productId")
        created_at_val = inq.get("createdAt")
        accepted_at_val = inq.get("acceptedAt")
        
        # Get seller info - FIXED: Use profile.* nested fields
        seller = None
        seller_subscription = None
        if seller_id_val:
            try:
                seller = await db.users.find_one(
                    {"_id": ObjectId(seller_id_val) if isinstance(seller_id_val, str) else seller_id_val},
                    projection={"profile.businessName": 1, "profile.city": 1, "profile.state": 1, "email": 1, "subscription": 1}
                )
                if seller:
                    seller_subscription = seller.get("subscription", {}).get("plan", "free")
            except:
                pass
        
        # Get buyer info - FIXED: Use profile.* nested fields
        buyer = None
        if buyer_id_val:
            try:
                buyer = await db.users.find_one(
                    {"_id": ObjectId(buyer_id_val) if isinstance(buyer_id_val, str) else buyer_id_val},
                    projection={"profile.businessName": 1, "profile.city": 1, "profile.state": 1, "email": 1}
                )
            except:
                pass
        
        # Get listing/product info
        listing = None
        category_name = None
        product_name_from_product = None
        if listing_id_val:
            try:
                listing = await db.sellerListings.find_one(
                    {"_id": ObjectId(listing_id_val) if isinstance(listing_id_val, str) else listing_id_val},
                    projection={"productName": 1, "categoryName": 1, "categoryId": 1, "productId": 1}
                )
                if listing:
                    category_name = listing.get("categoryName")
                    
                    # CRITICAL FIX: Get product name from products collection via productId
                    product_id_from_listing = listing.get("productId")
                    if product_id_from_listing:
                        try:
                            pid = ObjectId(product_id_from_listing) if isinstance(product_id_from_listing, str) else product_id_from_listing
                            product_doc = await db.products.find_one(
                                {"_id": pid},
                                projection={"name": 1, "family": 1, "variant": 1}
                            )
                            if product_doc:
                                product_name_from_product = product_doc.get("name")
                                # If no category from listing, try from product's category
                        except:
                            pass
                    
                    # If no category name, fetch from categories collection
                    if not category_name:
                        cat_id = listing.get("categoryId")
                        if cat_id:
                            try:
                                category_doc = await db.categories.find_one(
                                    {"_id": ObjectId(cat_id) if isinstance(cat_id, str) else cat_id},
                                    projection={"name": 1}
                                )
                                if category_doc:
                                    category_name = category_doc.get("name")
                            except:
                                pass
            except:
                pass
        
        # Apply category filter after getting data
        if category and category_name and category.lower() not in category_name.lower():
            continue
        
        # Get product name from various sources (priority order)
        # 1. Inquiry document (stored at creation time)
        # 2. Products collection (via listing.productId) - MOST RELIABLE
        # 3. Listing document (legacy field)
        product_name = inq.get("productName")
        if not product_name:
            product_name = product_name_from_product
        if not product_name and listing:
            product_name = listing.get("productName")
        
        result.append({
            "_id": inq_id,
            "buyer": {
                "id": str(buyer_id_val) if buyer_id_val else None,
                "name": (
                    inq.get("buyerInfo", {}).get("name") 
                    or (buyer.get("profile", {}).get("businessName") if buyer else None)
                ),
                "email": buyer.get("email") if buyer else None,
                "city": (
                    inq.get("buyerInfo", {}).get("city") 
                    or (buyer.get("profile", {}).get("city") if buyer else None)
                ),
                "state": (
                    inq.get("buyerInfo", {}).get("state") 
                    or (buyer.get("profile", {}).get("state") if buyer else None)
                ),
            },
            "seller": {
                "id": str(seller_id_val) if seller_id_val else None,
                "name": (
                    seller.get("profile", {}).get("businessName") 
                    or seller.get("email") 
                    if seller else None
                ),
                "email": seller.get("email") if seller else None,
                "city": seller.get("profile", {}).get("city") if seller else None,
                "state": seller.get("profile", {}).get("state") if seller else None,
            },
            "product": {
                "id": str(product_id_val) if product_id_val else None,
                "name": product_name,
                "listingId": str(listing_id_val) if listing_id_val else None,
            },
            # SSOT: Also include productName at top level for frontend compatibility
            "productName": product_name,
            "category": category_name,
            "quantity": inq.get("quantity"),
            "message": inq.get("message") or inq.get("requirementNote"),
            "status": inq.get("status"),
            "buyerType": inq.get("buyerType"),
            "createdAt": created_at_val.isoformat() if isinstance(created_at_val, datetime) else created_at_val,
            "acceptedAt": accepted_at_val.isoformat() if isinstance(accepted_at_val, datetime) else accepted_at_val,
            "quote": inq.get("quote"),
            "rejection": inq.get("rejection"),
            "report": inq.get("report"),
            # SSOT: Use camelCase for frontend consistency
            "sellerSubscriptionPlan": seller_subscription
        })
    
    # DATA INTEGRITY LOG: Verify response structure before sending
    response_data = {
        "inquiries": result,
        "total": total,
        "page": page,
        "pages": math.ceil(total / limit) if total > 0 else 1
    }
    logger.info(f"[DATA INTEGRITY] /api/admin/inquiries: total={total}, page={page}, pages={response_data['pages']}, result_count={len(result)}")
    
    return response_data


@api_router.get("/admin/inquiries/export")
async def admin_export_inquiries(
    admin: dict = Depends(require_admin),
    status: Optional[str] = Query(None),
    seller_id: Optional[str] = Query(None),
    buyer_id: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None)
):
    """
    Export inquiries as CSV-ready JSON data.
    
    SINGLE SOURCE OF TRUTH: All data from `inquiries` collection.
    """
    import io
    import csv
    from fastapi.responses import StreamingResponse
    
    query = {}
    if status:
        query["status"] = status
    if seller_id:
        query["sellerId"] = seller_id
    if buyer_id:
        query["buyerId"] = buyer_id
    
    if date_from or date_to:
        query["createdAt"] = {}
        if date_from:
            try:
                query["createdAt"]["$gte"] = datetime.fromisoformat(date_from.replace('Z', '+00:00'))
            except:
                pass
        if date_to:
            try:
                query["createdAt"]["$lte"] = datetime.fromisoformat(date_to.replace('Z', '+00:00'))
            except:
                pass
    
    inquiries = await db.inquiries.find(query).sort("createdAt", -1).to_list(10000)
    
    # Create CSV in memory
    output = io.StringIO()
    writer = csv.writer(output)
    
    # Write header
    writer.writerow([
        "ID", "Status", "Created At", "Product Name", "Quantity",
        "Buyer Name", "Buyer City", "Buyer Type",
        "Seller ID", "Seller Subscription",
        "Message", "Accepted At", "Rejected At"
    ])
    
    for inq in inquiries:
        # Get seller subscription
        seller_sub = "free"
        if inq.get("sellerId"):
            try:
                seller = await db.users.find_one(
                    {"_id": ObjectId(inq["sellerId"])},
                    projection={"subscription": 1}
                )
                if seller:
                    seller_sub = seller.get("subscription", {}).get("plan", "free")
            except:
                pass
        
        writer.writerow([
            str(inq["_id"]),
            inq.get("status", ""),
            inq.get("createdAt").isoformat() if isinstance(inq.get("createdAt"), datetime) else "",
            inq.get("productName", ""),
            inq.get("quantity", ""),
            inq.get("buyerInfo", {}).get("name", ""),
            inq.get("buyerInfo", {}).get("city", ""),
            inq.get("buyerType", ""),
            inq.get("sellerId", ""),
            seller_sub,
            inq.get("message", "") or inq.get("requirementNote", ""),
            inq.get("acceptedAt").isoformat() if isinstance(inq.get("acceptedAt"), datetime) else "",
            inq.get("rejectedAt").isoformat() if isinstance(inq.get("rejectedAt"), datetime) else ""
        ])
    
    output.seek(0)
    
    logger.info(f"[DATA INTEGRITY] /api/admin/inquiries/export: exported {len(inquiries)} inquiries")
    
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=inquiries_export_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"}
    )


# === Admin Dashboard Stats ===

@api_router.get("/admin/stats")
async def admin_get_stats(admin: dict = Depends(require_admin)):
    """
    Get admin dashboard statistics.
    
    SINGLE SOURCE OF TRUTH:
    - All inquiry/lead stats come from the `inquiries` collection
    - All subscription stats come from `users.subscription` object
    """
    # Get this month's date range for inquiry stats
    now = datetime.now(timezone.utc)
    month_start = datetime(now.year, now.month, 1)
    
    stats = {
        "users": {
            "total": await db.users.count_documents({}),
            "active": await db.users.count_documents({"accountStatus": {"$ne": "deleted"}}),
            "deleted": await db.users.count_documents({"accountStatus": "deleted"}),
            # SSOT: Use roles array
            "sellers": await db.users.count_documents({"roles": "seller"}),
            # SSOT: Use gst.status
            "pendingGst": await db.users.count_documents({"roles": "seller", "gst.status": "pending"})
        },
        "catalog": {
            "categories": await db.categories.count_documents({"isActive": {"$ne": False}}),  # SSOT: camelCase
            "products": await db.products.count_documents({"isActive": {"$ne": False}}),  # SSOT: camelCase
            "manufacturers": await db.manufacturers.count_documents({"status": "approved"}),
            "specTemplates": await db.specTemplates.count_documents({"isActive": {"$ne": False}})  # SSOT: camelCase
        },
        "listings": {
            "total": await db.sellerListings.count_documents({}),
            "active": await db.sellerListings.count_documents({"status": "active"}),
            "drafts": await db.sellerListings.count_documents({"status": "draft"}),
            "paused": await db.sellerListings.count_documents({"status": "paused"})
        },
        "requests": {
            # SSOT: manufacturer request writers use `manufacturerRequests`
            # (manufacturers.py:376); `manufacturer_requests` never receives a write.
            "pendingManufacturers": await db.manufacturerRequests.count_documents({"status": "pending"}),
            "pendingProducts": await db.product_requests.count_documents({"status": "pending"})
        },
        # SINGLE SOURCE OF TRUTH: All inquiry stats from inquiries collection
        "inquiries": {
            "total": await db.inquiries.count_documents({}),
            "pending": await db.inquiries.count_documents({"status": "pending"}),
            "accepted": await db.inquiries.count_documents({"status": "accepted"}),
            "rejected": await db.inquiries.count_documents({"status": "rejected"}),
            "reported": await db.inquiries.count_documents({"status": "reported"}),
            "thisMonth": await db.inquiries.count_documents({"createdAt": {"$gte": month_start}}),
            "accepted_this_month": await db.inquiries.count_documents({
                "status": "accepted",
                "acceptedAt": {"$gte": month_start}
            })
        },
        # Subscription stats - SSOT: use roles array
        "subscriptions": {
            "free": await db.users.count_documents({"roles": "seller", "subscription.plan": "free"}),
            "trial": await db.users.count_documents({"roles": "seller", "subscription.plan": "trial"}),
            "pro": await db.users.count_documents({"roles": "seller", "subscription.plan": "pro"}),
            # Legacy sellers without new subscription object default to free
            "noSubscription": await db.users.count_documents({
                "roles": "seller",
                "subscription": {"$exists": False}
            }),
            # Expiring in next 7 days
            "expiringSoon": await db.users.count_documents({
                "roles": "seller",
                "subscription.end_date": {
                    "$gte": now,
                    "$lte": now + timedelta(days=7)
                }
            })
        }
    }
    
    # DATA INTEGRITY LOG: Verify response structure
    logger.info(f"[DATA INTEGRITY] /api/admin/stats: users={stats['users']}, inquiries={stats['inquiries']}, subscriptions={stats['subscriptions']}")
    
    return {"stats": stats, "generatedAt": datetime.now(timezone.utc).isoformat()}


# === Admin Analytics Endpoint ===

@api_router.get("/admin/analytics")
async def admin_get_analytics(
    admin: dict = Depends(require_admin),
    days: int = Query(30, ge=1, le=90, description="Number of days for analytics")
):
    """
    Admin analytics endpoint for leads, sellers, and fraud monitoring.
    
    SINGLE SOURCE OF TRUTH:
    - All lead stats come from `inquiries` collection
    - All seller stats come from `users.subscription` object
    
    Returns:
    - Leads per day (last N days)
    - Approval vs rejection percentage
    - Top products by inquiries
    - Top sellers by inquiries
    - Fraud monitoring (high rejection ratio, spam detection)
    """
    now = datetime.now(timezone.utc)
    start_date = now - timedelta(days=days)
    
    # === Leads per day ===
    leads_pipeline = [
        {
            "$match": {
                "createdAt": {"$gte": start_date}
            }
        },
        {
            "$group": {
                "_id": {
                    "year": {"$year": "$createdAt"},
                    "month": {"$month": "$createdAt"},
                    "day": {"$dayOfMonth": "$createdAt"}
                },
                "count": {"$sum": 1},
                "accepted": {"$sum": {"$cond": [{"$eq": ["$status", "accepted"]}, 1, 0]}},
                "rejected": {"$sum": {"$cond": [{"$eq": ["$status", "rejected"]}, 1, 0]}},
                "pending": {"$sum": {"$cond": [{"$eq": ["$status", "pending"]}, 1, 0]}}
            }
        },
        {"$sort": {"_id.year": 1, "_id.month": 1, "_id.day": 1}}
    ]
    leads_per_day_raw = await db.inquiries.aggregate(leads_pipeline).to_list(None)
    
    # Format leads per day
    leads_per_day = []
    for item in leads_per_day_raw:
        date_str = f"{item['_id']['year']}-{item['_id']['month']:02d}-{item['_id']['day']:02d}"
        leads_per_day.append({
            "date": date_str,
            "total": item["count"],
            "accepted": item["accepted"],
            "rejected": item["rejected"],
            "pending": item["pending"]
        })
    
    # === Approval vs Rejection Rate ===
    total_inquiries = await db.inquiries.count_documents({"createdAt": {"$gte": start_date}})
    accepted_count = await db.inquiries.count_documents({"status": "accepted", "createdAt": {"$gte": start_date}})
    rejected_count = await db.inquiries.count_documents({"status": "rejected", "createdAt": {"$gte": start_date}})
    
    approval_rate = (accepted_count / total_inquiries * 100) if total_inquiries > 0 else 0
    rejection_rate = (rejected_count / total_inquiries * 100) if total_inquiries > 0 else 0
    
    # === Top Products by Inquiries ===
    top_products_pipeline = [
        {
            "$match": {
                "createdAt": {"$gte": start_date}
            }
        },
        {
            "$group": {
                "_id": "$product_name",
                "count": {"$sum": 1},
                "accepted": {"$sum": {"$cond": [{"$eq": ["$status", "accepted"]}, 1, 0]}},
                "listingId": {"$first": "$listing_id"}
            }
        },
        {"$sort": {"count": -1}},
        {"$limit": 10}
    ]
    top_products_raw = await db.inquiries.aggregate(top_products_pipeline).to_list(None)
    
    top_products = []
    for item in top_products_raw:
        top_products.append({
            "productName": item["_id"] or "Unknown",
            "inquiryCount": item["count"],
            "acceptedCount": item["accepted"],
            "conversionRate": (item["accepted"] / item["count"] * 100) if item["count"] > 0 else 0
        })
    
    # === Top Sellers by Inquiries ===
    top_sellers_pipeline = [
        {
            "$match": {
                "createdAt": {"$gte": start_date}
            }
        },
        {
            "$group": {
                "_id": "$sellerId",
                "count": {"$sum": 1},
                "accepted": {"$sum": {"$cond": [{"$eq": ["$status", "accepted"]}, 1, 0]}},
                "rejected": {"$sum": {"$cond": [{"$eq": ["$status", "rejected"]}, 1, 0]}}
            }
        },
        {"$sort": {"count": -1}},
        {"$limit": 10}
    ]
    top_sellers_raw = await db.inquiries.aggregate(top_sellers_pipeline).to_list(None)
    
    # Enrich with seller info
    top_sellers = []
    for item in top_sellers_raw:
        seller_info = None
        subscription_plan = "free"
        if item["_id"]:
            try:
                seller = await db.users.find_one(
                    {"_id": ObjectId(item["_id"])},
                    projection={"businessName": 1, "subscription": 1}
                )
                if seller:
                    seller_info = seller.get("businessName")
                    subscription_plan = seller.get("subscription", {}).get("plan", "free")
            except:
                pass
        
        rejection_ratio = (item["rejected"] / item["count"] * 100) if item["count"] > 0 else 0
        top_sellers.append({
            "sellerId": item["_id"],
            "sellerName": seller_info or "Unknown",
            "subscriptionPlan": subscription_plan,
            "inquiryCount": item["count"],
            "acceptedCount": item["accepted"],
            "rejectedCount": item["rejected"],
            "rejectionRatio": rejection_ratio
        })
    
    # === Fraud Monitoring ===
    # 1. High rejection ratio detection (sellers with >50% rejection rate and >5 inquiries)
    high_rejection_pipeline = [
        {
            "$match": {
                "createdAt": {"$gte": start_date}
            }
        },
        {
            "$group": {
                "_id": "$sellerId",
                "total": {"$sum": 1},
                "rejected": {"$sum": {"$cond": [{"$eq": ["$status", "rejected"]}, 1, 0]}}
            }
        },
        {
            "$match": {
                "total": {"$gte": 5}
            }
        },
        {
            "$addFields": {
                "rejectionRatio": {"$divide": ["$rejected", "$total"]}
            }
        },
        {
            "$match": {
                "rejectionRatio": {"$gte": 0.5}
            }
        },
        {"$sort": {"rejectionRatio": -1}},
        {"$limit": 10}
    ]
    high_rejection_raw = await db.inquiries.aggregate(high_rejection_pipeline).to_list(None)
    
    high_rejection_sellers = []
    for item in high_rejection_raw:
        seller_info = None
        if item["_id"]:
            try:
                seller = await db.users.find_one(
                    {"_id": ObjectId(item["_id"])},
                    projection={"businessName": 1, "email": 1}
                )
                if seller:
                    seller_info = {
                        "name": seller.get("businessName"),
                        "email": seller.get("email")
                    }
            except:
                pass
        
        high_rejection_sellers.append({
            "sellerId": item["_id"],
            "seller": seller_info,
            "totalInquiries": item["total"],
            "rejectedCount": item["rejected"],
            "rejectionRatio": round(item["rejectionRatio"] * 100, 1)
        })
    
    # 2. Lead spam detection (buyers sending >10 inquiries in a day)
    spam_detection_pipeline = [
        {
            "$match": {
                "createdAt": {"$gte": start_date}
            }
        },
        {
            "$group": {
                "_id": {
                    "buyerId": "$buyerId",
                    "date": {
                        "year": {"$year": "$createdAt"},
                        "month": {"$month": "$createdAt"},
                        "day": {"$dayOfMonth": "$createdAt"}
                    }
                },
                "count": {"$sum": 1}
            }
        },
        {
            "$match": {
                "count": {"$gte": 10}
            }
        },
        {"$sort": {"count": -1}},
        {"$limit": 10}
    ]
    spam_raw = await db.inquiries.aggregate(spam_detection_pipeline).to_list(None)
    
    potential_spam = []
    for item in spam_raw:
        buyer_info = None
        if item["_id"]["buyerId"]:
            try:
                buyer = await db.users.find_one(
                    {"_id": ObjectId(item["_id"]["buyerId"])},
                    projection={"businessName": 1, "email": 1}
                )
                if buyer:
                    buyer_info = {
                        "name": buyer.get("businessName"),
                        "email": buyer.get("email")
                    }
            except:
                pass
        
        date_str = f"{item['_id']['date']['year']}-{item['_id']['date']['month']:02d}-{item['_id']['date']['day']:02d}"
        potential_spam.append({
            "buyerId": item["_id"]["buyerId"],
            "buyer": buyer_info,
            "date": date_str,
            "inquiryCount": item["count"]
        })
    
    analytics = {
        "periodDays": days,
        "leads_per_day": leads_per_day,
        "rates": {
            "totalInquiries": total_inquiries,
            "accepted": accepted_count,
            "rejected": rejected_count,
            "approvalRate": round(approval_rate, 1),
            "rejectionRate": round(rejection_rate, 1)
        },
        "topProducts": top_products,
        "topSellers": top_sellers,
        "fraudMonitoring": {
            "high_rejection_sellers": high_rejection_sellers,
            "potential_spam_buyers": potential_spam
        }
    }
    
    logger.info(f"[DATA INTEGRITY] /api/admin/analytics: period={days}d, leads_count={len(leads_per_day)}, top_products={len(top_products)}, top_sellers={len(top_sellers)}")
    
    return analytics


# === Admin KPI Metrics Endpoint ===

@api_router.get("/admin/kpi-metrics")
async def admin_get_kpi_metrics(admin: dict = Depends(require_admin)):
    """
    Admin KPI metrics for revenue, subscriptions, and monetization signals.
    
    Returns comprehensive business metrics for the analytics dashboard:
    - Seller overview (total, active pro, conversion rate)
    - Subscription health (renewals, expired, churn)
    - Usage & monetization signals (limit exhaustion, upgrade interest)
    - Revenue metrics (current quarter)
    """
    now = datetime.now(timezone.utc)
    
    # Quarter calculation
    current_quarter = (now.month - 1) // 3
    quarter_start = datetime(now.year, current_quarter * 3 + 1, 1)
    
    # Month calculation
    month_start = datetime(now.year, now.month, 1)
    
    # === Seller Overview ===
    total_sellers = await db.users.count_documents({"isSeller": True})
    pro_sellers = await db.users.count_documents({
        "isSeller": True,
        "subscription.plan": "pro",
        "subscription.end_date": {"$gte": now}
    })
    trial_sellers = await db.users.count_documents({
        "isSeller": True,
        "subscription.plan": "trial",
        "subscription.end_date": {"$gte": now}
    })
    free_sellers = total_sellers - pro_sellers - trial_sellers
    
    # Conversion rate (Free → Pro)
    conversion_rate = (pro_sellers / total_sellers * 100) if total_sellers > 0 else 0
    
    # === Subscription Health ===
    # Renewals this quarter (users who renewed - have start_date in this quarter)
    renewals_this_quarter = await db.users.count_documents({
        "isSeller": True,
        "subscription.plan": "pro",
        "subscription.start_date": {"$gte": quarter_start}
    })
    
    # Expired subscriptions (end_date passed)
    expired_subscriptions = await db.users.count_documents({
        "isSeller": True,
        "subscription.end_date": {"$lt": now},
        "subscription.plan": {"$in": ["pro", "trial"]}
    })
    
    # Churn rate calculation
    total_ever_subscribed = pro_sellers + expired_subscriptions
    churn_rate = (expired_subscriptions / total_ever_subscribed * 100) if total_ever_subscribed > 0 else 0
    
    # Expiring soon (next 7 days)
    expiring_soon = await db.users.count_documents({
        "isSeller": True,
        "subscription.end_date": {
            "$gte": now,
            "$lte": now + timedelta(days=7)
        }
    })
    
    # === Usage & Monetization Signals ===
    # Free sellers who hit their inquiry limit this month
    FREE_MONTHLY_LIMIT = 5
    
    # Count free sellers who have accepted >= 5 inquiries this month
    limit_exhaustion_pipeline = [
        {
            "$match": {
                "status": "accepted",
                "acceptedAt": {"$gte": month_start}
            }
        },
        {
            "$group": {
                "_id": "$sellerId",
                "acceptedCount": {"$sum": 1}
            }
        },
        {
            "$match": {
                "acceptedCount": {"$gte": FREE_MONTHLY_LIMIT}
            }
        }
    ]
    sellers_at_limit = await db.inquiries.aggregate(limit_exhaustion_pipeline).to_list(None)
    
    # Filter to only free sellers
    sellers_at_limit_count = 0
    for seller in sellers_at_limit:
        if seller["_id"]:
            try:
                user = await db.users.find_one(
                    {"_id": ObjectId(seller["_id"])},
                    projection={"subscription": 1}
                )
                if user and user.get("subscription", {}).get("plan", "free") == "free":
                    sellers_at_limit_count += 1
            except:
                pass
    
    limit_exhaustion_rate = (sellers_at_limit_count / free_sellers * 100) if free_sellers > 0 else 0
    
    # === Revenue Metrics (Placeholder - would come from payment system) ===
    # Since we don't have actual payment integration, estimate based on Pro count
    QUARTERLY_PRICE = 999  # INR
    estimated_revenue_quarter = pro_sellers * QUARTERLY_PRICE
    
    # === Growth Trends (last 6 months) ===
    growth_trends = []
    for i in range(5, -1, -1):
        trend_month = now - timedelta(days=i * 30)
        month_name = trend_month.strftime("%b %Y")
        
        # Count sellers registered by that point
        sellers_by_month = await db.users.count_documents({
            "isSeller": True,
            "createdAt": {"$lte": trend_month}
        })
        
        # Count pro sellers at that point
        pro_by_month = await db.users.count_documents({
            "isSeller": True,
            "subscription.plan": "pro",
            "subscription.start_date": {"$lte": trend_month}
        })
        
        # Count inquiries for that month
        month_start_trend = datetime(trend_month.year, trend_month.month, 1)
        month_end_trend = month_start_trend + timedelta(days=30)
        inquiries_month = await db.inquiries.count_documents({
            "createdAt": {"$gte": month_start_trend, "$lt": month_end_trend}
        })
        
        growth_trends.append({
            "month": month_name,
            "totalSellers": sellers_by_month,
            "proSellers": pro_by_month,
            "freeSellers": sellers_by_month - pro_by_month,
            "inquiries": inquiries_month,
            "revenue": pro_by_month * QUARTERLY_PRICE // 3  # Monthly estimate
        })
    
    # === Auto-Generated Insights ===
    insights = []
    
    if limit_exhaustion_rate >= 30:
        insights.append({
            "type": "positive",
            "message": f"Free limit exhaustion is at {round(limit_exhaustion_rate, 1)}%, indicating strong upgrade pressure."
        })
    elif limit_exhaustion_rate >= 15:
        insights.append({
            "type": "neutral",
            "message": f"Free limit exhaustion is at {round(limit_exhaustion_rate, 1)}%, moderate upgrade pressure."
        })
    
    if conversion_rate >= 8:
        insights.append({
            "type": "positive",
            "message": f"Conversion rate is {round(conversion_rate, 1)}%, above SaaS industry average."
        })
    elif conversion_rate >= 3:
        insights.append({
            "type": "neutral",
            "message": f"Conversion rate is {round(conversion_rate, 1)}%, within SaaS industry range."
        })
    else:
        insights.append({
            "type": "warning",
            "message": f"Conversion rate is {round(conversion_rate, 1)}%, below SaaS industry average. Consider optimizing pricing page."
        })
    
    if churn_rate <= 5:
        insights.append({
            "type": "positive",
            "message": f"Churn rate is {round(churn_rate, 1)}%, indicating healthy retention."
        })
    elif churn_rate <= 10:
        insights.append({
            "type": "neutral",
            "message": f"Churn rate is {round(churn_rate, 1)}%, monitor for improvement opportunities."
        })
    else:
        insights.append({
            "type": "warning",
            "message": f"Churn rate is {round(churn_rate, 1)}%, consider retention initiatives."
        })
    
    kpi_metrics = {
        "sellerOverview": {
            "totalSellers": total_sellers,
            "proSellers": pro_sellers,
            "trialSellers": trial_sellers,
            "freeSellers": free_sellers,
            "conversionRate": round(conversion_rate, 1)
        },
        "subscriptionHealth": {
            "renewals_this_quarter": renewals_this_quarter,
            "expiredSubscriptions": expired_subscriptions,
            "churnRate": round(churn_rate, 1),
            "expiringSoon": expiring_soon
        },
        "monetizationSignals": {
            "free_sellers_at_limit": sellers_at_limit_count,
            "limit_exhaustion_rate": round(limit_exhaustion_rate, 1),
            "free_monthly_limit": FREE_MONTHLY_LIMIT
        },
        "revenue": {
            "quarterlyPrice": QUARTERLY_PRICE,
            "estimated_quarterly_revenue": estimated_revenue_quarter,
            "currency": "INR"
        },
        "growthTrends": growth_trends,
        "insights": insights,
        "generatedAt": now.isoformat()
    }
    
    logger.info(f"[DATA INTEGRITY] /api/admin/kpi-metrics: sellers={total_sellers}, pro={pro_sellers}, conversion={round(conversion_rate, 1)}%")
    
    return kpi_metrics


# ============== ADMIN LISTINGS (SELLER_LISTINGS SSOT) ==============
# 
# This is the Admin governance panel for seller_listings collection.
# SINGLE SOURCE OF TRUTH for all commercial data (pricing, stock, etc.)
#

@api_router.get("/admin/listings")
async def admin_get_listings(
    product_id: Optional[str] = Query(None, description="Filter by product ID"),
    seller_id: Optional[str] = Query(None, description="Filter by seller ID"),
    status: Optional[str] = Query(None, description="Filter by status (active/inactive)"),
    low_stock: Optional[int] = Query(None, description="Filter listings with stock <= this value"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    sort_by: str = Query("createdAt", description="Sort field"),
    sort_order: str = Query("desc", description="Sort order (asc/desc)"),
    admin: dict = Depends(require_admin)
):
    """
    Admin Listings Panel - View and manage seller_listings collection.
    
    This endpoint provides a governance view of all commercial listings.
    Returns listings with joined product and seller information.
    
    Filters:
    - product_id: Filter by product
    - seller_id: Filter by seller  
    - status: "active" or "inactive"
    - low_stock: Show listings with stock <= threshold
    
    Returns:
    - listings: Array of listing documents with product/seller info
    - total: Total count
    - page: Current page
    - pages: Total pages
    """
    listing_service = ListingService(db)
    
    skip = (page - 1) * limit
    order = -1 if sort_order.lower() == "desc" else 1
    
    result = await listing_service.get_listings_for_admin(
        product_id=product_id,
        seller_id=seller_id,
        status=status,
        low_stock_threshold=low_stock,
        skip=skip,
        limit=limit,
        sort_by=sort_by,
        sort_order=order
    )
    
    logger.info(f"[DATA INTEGRITY] /api/admin/listings: total={result['total']}, page={result['page']}, pages={result['pages']}, result_count={len(result['listings'])}")
    
    # ENTERPRISE STANDARD: Always serialize before return
    return success_response(result)


@api_router.get("/admin/listings/{listing_id}")
async def admin_get_listing_detail(
    listing_id: str,
    admin: dict = Depends(require_admin)
):
    """
    Get detailed listing information including product and seller data.
    """
    listing_service = ListingService(db)
    
    listing = await listing_service.get_listing_by_id(listing_id)
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    
    # Get product info
    product = await db.products.find_one({"_id": ObjectId(listing["productId"])})
    
    # Get seller info
    seller = await db.users.find_one(
        {"_id": ObjectId(listing["sellerId"])},
        {"_id": 1, "businessName": 1, "email": 1, "phone": 1, "city": 1, "state": 1}
    )
    
    # Compute aggregates for this product
    aggregates = await listing_service.get_product_aggregates(listing["productId"])
    
    return {
        "listing": listing,
        "product": serialize_mongo_doc(product) if product else None,
        "seller": serialize_mongo_doc(seller) if seller else None,
        "productAggregates": aggregates
    }


@api_router.patch("/admin/listings/{listing_id}")
async def admin_update_listing(
    listing_id: str,
    updates: Dict[str, Any] = Body(...),
    admin: dict = Depends(require_admin)
):
    """
    Admin update listing - can change status, stock, pricing tiers.
    
    Allowed fields:
    - status: "active" | "inactive"
    - stock: number
    - leadTime: number
    - pricingTiers: array of {minQty, maxQty, pricePerUnit}
    - currency: string
    """
    listing_service = ListingService(db)
    
    updated = await listing_service.update_listing(listing_id, updates)
    
    if not updated:
        raise HTTPException(status_code=404, detail="Listing not found")
    
    logger.info(f"[ADMIN] Updated listing {listing_id} by admin {admin.get('_id')}")
    
    return {"message": "Listing updated", "listing": updated}


@api_router.delete("/admin/listings/{listing_id}")
async def admin_delete_listing(
    listing_id: str,
    admin: dict = Depends(require_admin)
):
    """
    Admin hard delete a listing.
    Use with caution - prefer toggling status to inactive.
    """
    listing_service = ListingService(db)
    
    deleted = await listing_service.delete_listing(listing_id)
    
    if not deleted:
        raise HTTPException(status_code=404, detail="Listing not found")
    
    logger.info(f"[ADMIN] Deleted listing {listing_id} by admin {admin.get('_id')}")
    
    return {"message": "Listing deleted"}


@api_router.post("/admin/listings/{listing_id}/toggle-status")
async def admin_toggle_listing_status(
    listing_id: str,
    admin: dict = Depends(require_admin)
):
    """
    Toggle listing status between active and inactive.
    """
    listing_service = ListingService(db)
    
    updated = await listing_service.toggle_listing_status(listing_id)
    
    if not updated:
        raise HTTPException(status_code=404, detail="Listing not found")
    
    logger.info(f"[ADMIN] Toggled listing {listing_id} status to {updated.get('status')} by admin {admin.get('_id')}")
    
    return {"message": f"Listing status changed to {updated.get('status')}", "listing": updated}


@api_router.post("/admin/listings/cleanup-orphaned")
async def admin_cleanup_orphaned_listings(
    dry_run: bool = Query(True, description="If true, only report orphaned listings without deleting"),
    admin: dict = Depends(require_admin)
):
    """
    Find and optionally cleanup orphaned listings.
    
    Orphaned listings are those where:
    - The referenced product has been deleted
    - The referenced seller/user has been deleted
    
    Args:
        dry_run: If true, only report orphaned listings. If false, delete them.
    
    Returns:
        List of orphaned listing IDs and cleanup status.
    """
    # Find all listings
    listings = await db.sellerListings.find({}).to_list(1000)
    
    orphaned = []
    
    for listing in listings:
        listing_id = str(listing.get("_id"))
        product_id = listing.get("productId")
        seller_id = listing.get("sellerId")
        
        issues = []
        
        # Check product exists
        if product_id:
            product = await db.products.find_one({"_id": product_id})
            if not product:
                issues.append(f"Product {product_id} not found")
        else:
            issues.append("Missing productId")
        
        # Check seller exists
        if seller_id:
            seller = await db.users.find_one({"_id": seller_id})
            if not seller:
                issues.append(f"Seller {seller_id} not found")
        else:
            issues.append("Missing sellerId")
        
        if issues:
            orphaned.append({
                "listingId": listing_id,
                "productId": str(product_id) if product_id else None,
                "sellerId": str(seller_id) if seller_id else None,
                "issues": issues,
                "status": listing.get("status"),
                "createdAt": listing.get("createdAt").isoformat() if listing.get("createdAt") else None
            })
    
    deleted_count = 0
    if not dry_run and orphaned:
        # Delete orphaned listings
        orphaned_ids = [ObjectId(o["listingId"]) for o in orphaned]
        result = await db.sellerListings.delete_many({"_id": {"$in": orphaned_ids}})
        deleted_count = result.deleted_count
        logger.warning(f"[ADMIN CLEANUP] Deleted {deleted_count} orphaned listings by admin {admin.get('_id')}")
    
    return {
        "orphanedCount": len(orphaned),
        "orphanedListings": orphaned,
        "dryRun": dry_run,
        "deletedCount": deleted_count,
        "message": f"Found {len(orphaned)} orphaned listings" + (f", deleted {deleted_count}" if not dry_run else " (dry run - no changes made)")
    }


@api_router.get("/admin/listings/health")
async def admin_listings_health_check(
    admin: dict = Depends(require_admin)
):
    """
    Health check for listings data integrity.
    Returns statistics about listings and any data issues.
    """
    total_listings = await db.sellerListings.count_documents({})
    active_listings = await db.sellerListings.count_documents({"status": "active"})
    inactive_listings = await db.sellerListings.count_documents({"status": "inactive"})
    
    # Check for orphaned references
    pipeline = [
        {
            "$lookup": {
                "from": "products",
                "localField": "productId",
                "foreignField": "_id",
                "as": "product"
            }
        },
        {
            "$lookup": {
                "from": "users",
                "localField": "sellerId",
                "foreignField": "_id",
                "as": "seller"
            }
        },
        {
            "$project": {
                "hasProduct": {"$gt": [{"$size": "$product"}, 0]},
                "hasSeller": {"$gt": [{"$size": "$seller"}, 0]}
            }
        },
        {
            "$group": {
                "_id": None,
                "total": {"$sum": 1},
                "orphanedProducts": {"$sum": {"$cond": ["$has_product", 0, 1]}},
                "orphanedSellers": {"$sum": {"$cond": ["$has_seller", 0, 1]}}
            }
        }
    ]
    
    result = await db.sellerListings.aggregate(pipeline).to_list(1)
    
    health_data = result[0] if result else {"total": 0, "orphanedProducts": 0, "orphanedSellers": 0}
    
    # Check for missing fields
    missing_product_id = await db.sellerListings.count_documents({"productId": {"$exists": False}})
    missing_seller_id = await db.sellerListings.count_documents({"sellerId": {"$exists": False}})
    string_product_ids = await db.sellerListings.count_documents({"productId": {"$type": "string"}})
    string_seller_ids = await db.sellerListings.count_documents({"sellerId": {"$type": "string"}})
    
    return {
        "status": "healthy" if health_data.get("orphanedProducts", 0) == 0 and health_data.get("orphanedSellers", 0) == 0 else "issues_found",
        "totalListings": total_listings,
        "activeListings": active_listings,
        "inactiveListings": inactive_listings,
        "orphanedProducts": health_data.get("orphanedProducts", 0),
        "orphanedSellers": health_data.get("orphanedSellers", 0),
        "missing_product_id": missing_product_id,
        "missing_sellerId": missing_seller_id,
        "string_product_ids": string_product_ids,
        "string_seller_ids": string_seller_ids,
        "issues": [
            f"{health_data.get('orphaned_products', 0)} listings with deleted products",
            f"{health_data.get('orphaned_sellers', 0)} listings with deleted sellers",
            f"{missing_product_id} listings missing productId",
            f"{missing_seller_id} listings missing sellerId",
            f"{string_product_ids} listings with string productId (should be ObjectId)",
            f"{string_seller_ids} listings with string sellerId (should be ObjectId)"
        ] if any([
            health_data.get("orphanedProducts", 0),
            health_data.get("orphanedSellers", 0),
            missing_product_id,
            missing_seller_id,
            string_product_ids,
            string_seller_ids
        ]) else []
    }


# ============== ADMIN LISTINGS - DROPDOWN DATA ==============
# 
# These endpoints provide searchable dropdown data for filtering listings
#

@api_router.get("/admin/listings/dropdown/products")
async def admin_get_products_for_dropdown(
    search: Optional[str] = Query(None, description="Search term for product name"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
    admin: dict = Depends(require_admin)
):
    """
    Get products for searchable dropdown filter.
    Returns minimal data: _id and name only.
    """
    # Include products with status=active, status=None, or no status field
    query = {
        "$or": [
            {"status": "active"},
            {"status": None},
            {"status": {"$exists": False}}
        ]
    }
    if search:
        query["name"] = {"$regex": search, "$options": "i"}
    
    cursor = db.products.find(
        query,
        {"_id": 1, "name": 1, "category_id": 1}
    ).sort("name", 1).limit(limit)
    
    products = await cursor.to_list(length=limit)
    
    return {
        "products": [
            {
                "_id": str(p["_id"]),
                "name": p.get("name", "Unknown")
            }
            for p in products
        ]
    }


@api_router.get("/admin/listings/dropdown/sellers")
async def admin_get_sellers_for_dropdown(
    search: Optional[str] = Query(None, description="Search term for seller name/email"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
    admin: dict = Depends(require_admin)
):
    """
    Get sellers for searchable dropdown filter.
    Returns minimal data: _id, business_name, email.
    """
    query = {"isSeller": True}
    if search:
        query["$or"] = [
            {"businessName": {"$regex": search, "$options": "i"}},
            {"email": {"$regex": search, "$options": "i"}}
        ]
    
    cursor = db.users.find(
        query,
        {"_id": 1, "businessName": 1, "email": 1}
    ).sort("businessName", 1).limit(limit)
    
    sellers = await cursor.to_list(length=limit)
    
    return {
        "sellers": [
            {
                "_id": str(s["_id"]),
                "businessName": s.get("businessName") or s.get("email", "Unknown"),
                "email": s.get("email", "")
            }
            for s in sellers
        ]
    }


# ============== SELLER BADGE SYSTEM ==============
# Badge Types: none, choice (UdyogConnect Choice), trusted (UdyogConnect Trusted)

VALID_BADGE_TYPES = ["none", "choice", "trusted"]

class UpdateBadgeRequest(BaseModel):
    badgeType: str = Field(..., description="Badge type: none, choice, or trusted")
    
    @field_validator('badgeType')
    @classmethod
    def validate_badge_type(cls, v):
        if v not in VALID_BADGE_TYPES:
            raise ValueError(f"Invalid badge type. Must be one of: {VALID_BADGE_TYPES}")
        return v


@api_router.put("/admin/sellers/{seller_id}/badge")
async def admin_update_seller_badge(
    seller_id: str,
    request: UpdateBadgeRequest,
    admin: dict = Depends(require_admin)
):
    """
    Admin endpoint to update user badge.
    Works for all users, not just sellers.
    
    Badge Types:
    - none: No badge
    - choice: UdyogConnect Choice (yellow badge)
    - trusted: UdyogConnect Trusted (green badge)
    """
    try:
        user_oid = ObjectId(seller_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid user ID format")
    
    # Verify user exists - works for any user, not just sellers
    user = await db.users.find_one({"_id": user_oid})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Update badge
    result = await db.users.update_one(
        {"_id": user_oid},
        {
            "$set": {
                "badgeType": request.badgeType,
                "badgeUpdatedAt": datetime.now(timezone.utc),
                "badgeUpdatedBy": str(admin["_id"])
            }
        }
    )
    
    if result.modified_count == 0 and user.get("badgeType") != request.badgeType:
        raise HTTPException(status_code=500, detail="Failed to update badge")
    
    logger.info(f"Admin {admin.get('email')} updated user {seller_id} badge to {request.badgeType}")
    
    return {
        "success": True,
        "message": f"Badge updated to {request.badgeType}",
        "sellerId": seller_id,
        "badgeType": request.badgeType
    }


@api_router.get("/admin/sellers")
async def admin_get_sellers(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None),
    badgeFilter: Optional[str] = Query(None, description="Filter by badge type"),
    admin: dict = Depends(require_admin)
):
    """
    Admin endpoint to get all sellers with badge info.
    """
    # SSOT: Sellers are identified by having 'seller' in their roles array
    query = {"roles": "seller"}
    
    if search:
        query["$or"] = [
            {"businessName": {"$regex": search, "$options": "i"}},
            {"email": {"$regex": search, "$options": "i"}},
            {"gstNumber": {"$regex": search, "$options": "i"}}
        ]
    
    if badgeFilter and badgeFilter in VALID_BADGE_TYPES:
        query["badgeType"] = badgeFilter
    
    skip = (page - 1) * limit
    
    total = await db.users.count_documents(query)
    
    cursor = db.users.find(
        query,
        {
            "_id": 1, "businessName": 1, "email": 1, "phone": 1,
            "gstNumber": 1, "gst.verified": 1, "badgeType": 1,
            "city": 1, "state": 1, "createdAt": 1, "status": 1
        }
    ).sort("createdAt", -1).skip(skip).limit(limit)
    
    sellers = await cursor.to_list(length=limit)
    
    return {
        "sellers": [
            {
                "_id": str(s["_id"]),
                "businessName": s.get("businessName", ""),
                "email": s.get("email", ""),
                "phone": s.get("phone", ""),
                "gstNumber": s.get("gstNumber", ""),
                "gstVerified": (s.get("gst") or {}).get("verified") is True,
                "badgeType": s.get("badgeType", "none"),
                "city": s.get("city", ""),
                "state": s.get("state", ""),
                "createdAt": s.get("createdAt").isoformat() if s.get("createdAt") else None,
                "status": s.get("status", "active")
            }
            for s in sellers
        ],
        "total": total,
        "page": page,
        "totalPages": (total + limit - 1) // limit
    }


# ============== HEALTH CHECK ==============

@api_router.get("/")
async def root():
    return {"message": "B2B Marketplace API", "status": "running"}



# ================== HEALTH ENDPOINTS ==================
#
# HEALTH CHECK STRATEGY:
# ======================
#
# /api/health (PUBLIC - Liveness Probe)
# - Purpose: Kubernetes/Docker liveness check
# - Returns: 200 if app process is running
# - Does NOT check dependencies
# - Safe to expose publicly (reveals nothing sensitive)
# - Use case: Load balancer health checks, uptime monitoring
#
# /api/health/ready (SEMI-PUBLIC - Readiness Probe)
# - Purpose: Kubernetes readiness check
# - Returns: 200 if app can serve requests (DB connected)
# - Checks: MongoDB (required), Firebase (optional)
# - Returns 503 if critical dependencies are down
# - Use case: K8s to know when to route traffic
# - Note: Exposes dependency status - consider restricting in production
#
# /api/health/detailed (ADMIN ONLY)
# - Purpose: Debugging and diagnostics
# - Returns: Full system stats, collection counts, metrics
# - Requires admin authentication
# - Never expose publicly
#

@api_router.get("/health")
async def health_check():
    """
    Liveness Probe (PUBLIC)
    
    Purpose: Confirm the application process is running.
    
    Usage:
    - Kubernetes livenessProbe
    - Load balancer health checks
    - Uptime monitoring services (Pingdom, UptimeRobot)
    
    This endpoint:
    - Does NOT check MongoDB, Firebase, or any dependency
    - Returns 200 as long as the Python process is alive
    - Is intentionally lightweight (no DB calls)
    
    Returns:
        200: {"status": "healthy", "timestamp": "..."}
    """
    return {
        "status": "healthy",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


@api_router.get("/health/ready")
async def readiness_check():
    """
    Readiness Probe (SEMI-PUBLIC)
    
    Purpose: Confirm the application can serve requests.
    
    Usage:
    - Kubernetes readinessProbe
    - Deployment verification
    - CI/CD pipeline health checks
    
    This endpoint checks:
    - MongoDB: REQUIRED (503 if unavailable)
    - Firebase: OPTIONAL (warning only, doesn't affect status)
    
    Security Note:
    - Exposes dependency health status
    - Consider restricting to internal networks in production
    - Does NOT expose credentials or sensitive data
    
    Returns:
        200: All critical dependencies healthy
        503: One or more critical dependencies unavailable
    """
    checks = {
        "mongodb": {"status": "unknown", "latency_ms": None},
        "firebase": {"status": "unknown"},
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

    overall_healthy = True

    # ---------- MongoDB (REQUIRED) ----------
    try:
        start = time.time()
        await db.command("ping")
        latency = (time.time() - start) * 1000

        checks["mongodb"] = {
            "status": "connected",
            "latency_ms": round(latency, 2)
        }
    except Exception as e:
        checks["mongodb"] = {
            "status": "error",
            "error": str(e) if not IS_PRODUCTION else "Connection failed"
        }
        overall_healthy = False
        metrics.record_db_error("health_check", str(e))

    # ---------- Firebase (OPTIONAL) ----------
    if firebase_initialized:
        try:
            firebase_auth.list_users(max_results=1)
            checks["firebase"] = {
                "status": "initialized",
                "sdkReady": True
            }
        except Exception:
            # Firebase issues don't make the app unhealthy
            checks["firebase"] = {
                "status": "warning",
                "sdkReady": True,
                "note": "SDK initialized but may have issues"
            }
    else:
        checks["firebase"] = {
            "status": "disabled",
            "sdkReady": False,
            "note": "Firebase not configured"
        }

    checks["overall"] = "healthy" if overall_healthy else "degraded"
    status_code = 200 if overall_healthy else 503

    return JSONResponse(content=checks, status_code=status_code)


@api_router.get("/health/db-info")
async def db_info_check():
    """
    Database Information Endpoint (PUBLIC - for debugging)
    
    Returns database name, collections, and user count.
    Useful for verifying the correct database is connected.
    
    NOTE: Remove or restrict this endpoint in production after verification.
    """
    try:
        # Get database name
        db_name = db.name
        
        # List collections
        collections = await db.list_collection_names()
        
        # Count users
        user_count = await db.users.count_documents({})
        
        # Get sample firebaseUid (masked for privacy)
        sample_user = await db.users.find_one({}, {"firebaseUid": 1, "_id": 0})
        sample_uid = None
        if sample_user and sample_user.get("firebaseUid"):
            uid = sample_user["firebaseUid"]
            sample_uid = f"{uid[:8]}...{uid[-4:]}" if len(uid) > 12 else uid
        
        return {
            "status": "connected",
            "databaseName": db_name,
            "expectedDatabase": "b2b_marketplace",
            "databaseCorrect": db_name == "b2b_marketplace",
            "collections": sorted(collections),
            "collectionCount": len(collections),
            "userCount": user_count,
            "sample_firebaseUid_masked": sample_uid,
            "env_db_name": DB_NAME,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        return JSONResponse(
            content={
                "status": "error",
                "error": str(e),
                "env_db_name": DB_NAME
            },
            status_code=500
        )


@api_router.post("/admin/migrate/normalize-category-ids")
async def admin_migrate_category_ids(admin: dict = Depends(require_admin)):
    """
    One-time migration to normalize categoryId field in products collection.
    
    This fixes the issue where some products have:
    - category_id (string) 
    - categoryId (ObjectId)
    
    After this migration, all products will have both fields for backward compatibility.
    """
    fixed_count = 0
    errors = []
    
    # Find all products
    products = await db.products.find({}).to_list(1000)
    
    for prod in products:
        update_needed = {}
        
        # Case 1: Has category_id (string) but no categoryId (ObjectId)
        if "category_id" in prod and "categoryId" not in prod:
            try:
                update_needed["categoryId"] = ObjectId(prod["category_id"])
            except Exception as e:
                errors.append(f"Product {prod['_id']}: Invalid category_id format - {e}")
                continue
        
        # Case 2: Has categoryId (ObjectId) but no category_id (string)
        elif "categoryId" in prod and "category_id" not in prod:
            update_needed["category_id"] = str(prod["categoryId"])
        
        # Case 3: Has category_id as string but categoryId is also string (wrong type)
        elif "categoryId" in prod and isinstance(prod["categoryId"], str):
            try:
                update_needed["categoryId"] = ObjectId(prod["categoryId"])
            except Exception as e:
                errors.append(f"Product {prod['_id']}: Invalid categoryId format - {e}")
                continue
        
        if update_needed:
            await db.products.update_one(
                {"_id": prod["_id"]},
                {"$set": update_needed}
            )
            # categoryId changes the SEO source: queue a refresh (never fails the migration)
            from services.seo_refresh_queue import enqueue_for_product as _enq
            await _enq(db, prod["_id"], "product_category_normalized")
            fixed_count += 1
    
    logger.info(f"Admin {admin['email']} ran category ID migration: {fixed_count} products fixed")
    
    return {
        "message": f"Migration complete. Fixed {fixed_count} products.",
        "fixedCount": fixed_count,
        "errors": errors,
        "totalProducts": len(products)
    }


@api_router.post("/admin/migrate/generate-seo-slugs")
async def admin_migrate_generate_seo_slugs(admin: dict = Depends(require_admin)):
    """
    One-time migration to generate SEO-optimized slugs for products without slugs.
    
    Format: {product-name}-{category}-supplier-india
    
    This ensures all existing products have keyword-rich slugs for SEO.
    Only runs on products where slug is null/empty.
    """
    from services.seo_service import seo_service
    
    # Get all existing slugs for uniqueness check
    existing_slugs = await db.products.distinct("slug")
    existing_slugs = [s for s in existing_slugs if s]  # Filter out None/empty
    
    # Find all products without slugs
    products = await db.products.find({
        "$or": [
            {"slug": None},
            {"slug": ""},
            {"slug": {"$exists": False}}
        ]
    }).to_list(5000)
    
    if not products:
        return {
            "success": True,
            "message": "No products need slug migration",
            "updated": 0,
            "total": 0
        }
    
    # Load categories for slug generation
    categories = await db.categories.find({}).to_list(500)
    category_map = {str(c["_id"]): c for c in categories}
    
    updated_count = 0
    errors = []
    
    for prod in products:
        try:
            product_name = prod.get("name", "")
            if not product_name:
                continue
            
            # Get category name
            cat_id = prod.get("categoryId")
            category_name = None
            if cat_id:
                cat_str = str(cat_id)
                if cat_str in category_map:
                    category_name = category_map[cat_str].get("name")
            
            # Generate slug
            new_slug = seo_service.generate_seo_slug(product_name, category_name, existing_slugs)
            
            # Update product. A new slug is a new public URL: invalidate any prior approval
            # so the product is not public under an unvalidated URL until the worker re-approves it.
            # The revocation rule (PENDING status, cleared errors, cleared approval
            # binding) comes from the shared helper, not from this call site.
            from services.seo_source_fingerprint import seo_revocation_update
            await db.products.update_one(
                {"_id": prod["_id"]},
                {"$set": {
                    "slug": new_slug,
                    "updatedAt": datetime.now(timezone.utc),
                    **seo_revocation_update({"name": product_name}, "PENDING"),
                }}
            )
            # The slug is the public URL: queue a refresh (never fails the migration)
            from services.seo_refresh_queue import enqueue_for_product as _enq
            await _enq(db, prod["_id"], "product_slug_backfilled")
            
            # Add to existing slugs to ensure next iteration doesn't duplicate
            existing_slugs.append(new_slug)
            updated_count += 1
            
        except Exception as e:
            errors.append({
                "productId": str(prod.get("_id")),
                "name": prod.get("name"),
                "error": str(e)
            })
    
    return {
        "success": True,
        "message": "Slug migration complete",
        "updated": updated_count,
        "total": len(products),
        "errors": errors[:10] if errors else []
    }


@api_router.post("/admin/migrate/seo-v2-full")
async def admin_migrate_seo_v2_full(
    force_regenerate: bool = False,
    admin: dict = Depends(require_admin)
):
    """
    Complete SEO v2.0 migration for all products and categories.
    
    Performs:
    1. Regenerate slugs for all categories
    2. Regenerate slugs for all products (format: {product-name}-{category}-supplier-india)
    3. Store legacy IDs and slugs for 301 redirect mapping
    4. Validate migration completeness
    
    Args:
        force_regenerate: If true, regenerate ALL slugs even if they already exist
    
    Returns:
        Complete migration report with stats
    """
    from services.seo_migration_service import SEOMigrationService
    
    logger.info(f"[SEO Migration] Admin {admin.get('email')} initiated SEO v2.0 migration, force={force_regenerate}")
    
    migration_service = SEOMigrationService(db)
    report = await migration_service.run_full_migration(force_regenerate)
    
    return report


@api_router.get("/admin/migrate/seo-v2-validate")
async def admin_validate_seo_v2(admin: dict = Depends(require_admin)):
    """
    Validate SEO v2.0 migration completeness.
    
    Checks:
    - No null slugs in products or categories
    - No duplicate slugs
    - All slugs match v2 pattern
    
    Returns:
        Validation report with any issues found
    """
    from services.seo_migration_service import SEOMigrationService
    
    migration_service = SEOMigrationService(db)
    validation = await migration_service.validate_migration()
    
    return validation


@api_router.get("/redirect/product/{identifier}")
async def get_product_redirect(identifier: str):
    """
    Get 301 redirect target for old product URL.
    
    Supports:
    - Old ObjectId-based URLs: /product/{objectId}
    - Old legacy slugs: /product/{old-slug}
    
    Returns:
        Redirect target slug for 301 redirect
    """
    from services.seo_migration_service import SEOMigrationService
    from urllib.parse import unquote
    
    decoded = unquote(identifier)
    migration_service = SEOMigrationService(db)
    
    new_slug = await migration_service.get_redirect_mapping("product", decoded)
    
    if new_slug:
        return {
            "redirect": True,
            "status": 301,
            "from": f"/product/{identifier}",
            "to": f"/product/{new_slug}",
            "slug": new_slug
        }
    
    # Not found - no redirect needed (might be current slug)
    return {
        "redirect": False,
        "status": 200,
        "message": "No redirect needed or identifier not found"
    }


@api_router.get("/redirect/category/{identifier}")
async def get_category_redirect(identifier: str):
    """
    Get 301 redirect target for old category URL.
    
    Supports:
    - Old ObjectId-based URLs: /category/{objectId}
    - Old legacy slugs: /category/{old-slug}
    
    Returns:
        Redirect target slug for 301 redirect
    """
    from services.seo_migration_service import SEOMigrationService
    from urllib.parse import unquote
    
    decoded = unquote(identifier)
    migration_service = SEOMigrationService(db)
    
    new_slug = await migration_service.get_redirect_mapping("category", decoded)
    
    if new_slug:
        return {
            "redirect": True,
            "status": 301,
            "from": f"/category/{identifier}",
            "to": f"/category/{new_slug}",
            "slug": new_slug
        }
    
    return {
        "redirect": False,
        "status": 200,
        "message": "No redirect needed or identifier not found"
    }


# ================================================================
# ENTERPRISE INFRASTRUCTURE ENDPOINTS
# ================================================================

@api_router.post("/admin/enterprise/create-indexes")
async def admin_create_indexes(admin: dict = Depends(require_admin)):
    """
    Create all enterprise indexes for scalability.
    
    Indexes created:
    - products: slug (unique), categoryId, isActive, text search
    - categories: slug (unique), isActive
    - sellerListings: productId, sellerId, price sorting
    - users: email (unique), firebaseUid, role
    - quotes: buyerId, sellerId, productId, status
    
    Safe to run multiple times (idempotent).
    """
    from services.index_migration import run_index_migration
    
    logger.info(f"[Enterprise] Admin {admin.get('email')} initiated index creation")
    
    results = await run_index_migration(db)
    
    return {
        "success": len(results["errors"]) == 0,
        "created": results["created"],
        "existed": results["existed"],
        "errors": results["errors"],
        "message": f"Created {len(results['created'])} indexes, {len(results['existed'])} already existed"
    }


@api_router.get("/admin/enterprise/index-stats")
async def admin_get_index_stats(admin: dict = Depends(require_admin)):
    """
    Get index statistics for all collections.
    """
    from services.index_migration import get_index_stats
    
    stats = await get_index_stats(db)
    
    return {
        "collections": stats,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


@api_router.get("/enterprise/resolve/product/{identifier}")
async def resolve_product_endpoint(identifier: str):
    """
    Enterprise product resolver endpoint.
    
    Uses TOKEN-BASED matching for flexible URL resolution:
    - ObjectId (fastest)
    - Exact slug (SEO)
    - Token-based fuzzy matching (handles partial/reordered slugs)
    - Legacy ID (redirects)
    
    Returns canonical URL for SEO.
    """
    from services.slug_resolver_service import create_slug_resolver
    from urllib.parse import unquote
    
    decoded = unquote(identifier)
    resolver = create_slug_resolver(db)
    
    product, needs_redirect, canonical_slug, _ = await resolver.resolve_slug(decoded)
    
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Publication policy: this public resolver returns SEO text, so it must only
    # answer for a product that is publicly visible (approved, not deleted/deactivated).
    # Anything else is the same 404 as not found (no existence leak).
    from services.publication_eligibility import product_is_publicly_visible, publicly_listed_product_ids
    if not product_is_publicly_visible(product):
        raise HTTPException(status_code=404, detail="Product not found")
    # Eligible active seller listing is mandatory (same rule as /products/detail).
    if product["_id"] not in await publicly_listed_product_ids(db, [product["_id"]]):
        raise HTTPException(status_code=404, detail="Product not found")
    
    return {
        "product": {
            "_id": str(product["_id"]),
            "name": product.get("name"),
            "slug": product.get("slug"),
            "seoTitle": product.get("seoTitle"),
            "seoDescription": product.get("seoDescription")
        },
        "redirect": {
            "needed": needs_redirect,
            "canonicalSlug": canonical_slug,
            "canonicalUrl": f"https://udyogconnect.in/products/{canonical_slug}" if canonical_slug else None
        }
    }


@api_router.get("/enterprise/resolve/category/{identifier}")
async def resolve_category_endpoint(identifier: str):
    """
    Enterprise category resolver endpoint.
    
    Resolves category by:
    - ObjectId (fastest)
    - Slug (SEO)
    
    Returns canonical URL for SEO.
    """
    from services.slug_resolver_service import create_slug_resolver
    from urllib.parse import unquote
    
    decoded = unquote(identifier)
    resolver = create_slug_resolver(db)
    
    # Use the deterministic resolver for categories (Batch 6)
    category, needs_redirect, canonical_slug = await resolver.resolve_category_slug(decoded)
    
    if not category:
        # Fallback: Try direct ObjectId lookup
        if len(decoded) == 24:
            try:
                oid = ObjectId(decoded)
                category = await db.categories.find_one({"_id": oid})
                if category:
                    canonical_slug = category.get("slug")
                    needs_redirect = bool(canonical_slug) and decoded != canonical_slug
            except Exception:
                pass
    
    if not category:
        raise HTTPException(status_code=404, detail="Category not found")
    
    # Batch 6: never advertise a redirect to a null target — a category
    # without a backfilled slug is served as-is (no ambiguous redirect).
    if not canonical_slug:
        needs_redirect = False
    return {
        "category": {
            "_id": str(category["_id"]),
            "name": category.get("name"),
            "slug": canonical_slug,
            "seoTitle": category.get("seoTitle"),
            "seoDescription": category.get("seoDescription")
        },
        "redirect": {
            "needed": needs_redirect,
            "canonicalSlug": canonical_slug,
            "canonicalUrl": f"https://udyogconnect.in/categories/{canonical_slug}" if canonical_slug else None
        }
    }


# ================================================================
# SEARCH ANALYTICS & CITY SEO ENDPOINTS
# ================================================================

@api_router.post("/search/track")
async def track_search(
    keyword: str,
    city: str = None,
    product_matched: str = None,
    results_count: int = 0
):
    """
    Track a search event for analytics.
    
    Called after search completes to track:
    - Keywords users search for
    - Cities they filter by
    - Whether products were matched
    
    Public endpoint (no auth required for tracking).
    """
    from services.search_analytics_service import create_search_analytics_service
    
    service = create_search_analytics_service(db)
    
    product_oid = None
    if product_matched and len(product_matched) == 24:
        try:
            product_oid = ObjectId(product_matched)
        except:
            pass
    
    result = await service.track_search(
        keyword=keyword,
        city=city,
        product_matched=product_oid,
        results_count=results_count
    )
    
    return {"success": True, "tracked": result is not None}


@api_router.get("/admin/search/insights")
async def get_search_insights(
    limit: int = Query(50, ge=1, le=200),
    days: int = Query(30, ge=1, le=365),
    city: str = None,
    has_match: bool = None,
    admin: dict = Depends(require_admin)
):
    """
    Get search analytics insights for admin dashboard.
    
    Returns:
    - Top searched keywords
    - Match rates
    - City demand
    """
    from services.search_analytics_service import create_search_analytics_service
    
    service = create_search_analytics_service(db)
    
    # Get overall stats
    stats = await service.get_search_stats()
    
    # Get top searches
    top_searches = await service.get_top_searches(
        limit=limit,
        days=days,
        city=city,
        has_match=has_match
    )
    
    # Get unmatched searches (content gaps)
    unmatched = await service.get_unmatched_searches(limit=20, min_count=3)
    
    # Get city demand
    city_demand = await service.get_city_search_demand(min_count=5)
    
    return {
        "stats": stats,
        "topSearches": top_searches,
        "unmatchedSearches": unmatched,
        "cityDemand": city_demand
    }


@api_router.get("/admin/search/setup-indexes")
async def setup_search_analytics_indexes_endpoint(admin: dict = Depends(require_admin)):
    """Create indexes for searchAnalytics collection."""
    from services.search_analytics_service import setup_search_analytics_indexes
    
    created = await setup_search_analytics_indexes(db)
    
    return {
        "success": True,
        "indexesCreated": created
    }


@api_router.get("/products/{product_slug}/city/{city}")
async def get_city_product_page(
    product_slug: str,
    city: str,
    intent: Optional[str] = Query(None, description="Programmatic SEO intent: price|buy|suppliers|wholesale|cheap"),
):
    """
    Get city-specific product page data (optionally scoped to an intent).

    URL Pattern:
      /products/{product-slug}/{city}                          — plain city page
      /products/{product-slug}/{city}?intent=price             — intent+city page

    Returns 404 if product doesn't exist or no sellers in that city.
    Canonical URL always points to the main product page.
    """
    from services.city_seo_service import create_city_seo_service
    from urllib.parse import unquote
    
    decoded_slug = unquote(product_slug)
    decoded_city = unquote(city)
    
    service = create_city_seo_service(db)
    
    data = await service.get_city_page_data(decoded_slug, decoded_city, intent=intent)
    
    if not data:
        raise HTTPException(
            status_code=404, 
            detail=f"No sellers for this product in {decoded_city}"
        )
    
    return data


@api_router.get("/products/{product_slug}/intent/{intent}/in/{city}")
async def get_intent_city_product_page(product_slug: str, intent: str, city: str):
    """
    Programmatic SEO: GET /products/{slug}/intent/{intent}/in/{city}
    Mirrors the city endpoint but always enforces intent.
    Path-based alternative to ?intent= query param for cleaner URLs.
    """
    from services.city_seo_service import create_city_seo_service
    from services.seo_service import SUPPORTED_INTENTS
    from urllib.parse import unquote

    if intent not in SUPPORTED_INTENTS:
        raise HTTPException(status_code=404, detail=f"Unsupported intent '{intent}'")

    decoded_slug = unquote(product_slug)
    decoded_city = unquote(city)

    service = create_city_seo_service(db)
    data = await service.get_city_page_data(decoded_slug, decoded_city, intent=intent)

    if not data:
        raise HTTPException(
            status_code=404,
            detail=f"No sellers for this product in {decoded_city}"
        )
    return data


@api_router.get("/products/{product_slug}/cities")
async def get_product_available_cities(product_slug: str):
    """
    Get all cities with sellers for a product.
    
    Used for:
    - Internal linking on product page
    - City navigation
    - Sitemap city pages
    """
    from services.city_seo_service import create_city_seo_service
    from services.resolver_service import create_resolver
    from urllib.parse import unquote
    
    decoded_slug = unquote(product_slug)
    
    # Resolve product
    resolver = create_resolver(db)
    from services.publication_eligibility import product_is_publicly_visible, PRODUCT_VISIBILITY_PROJECTION
    product = await resolver.resolve_product(decoded_slug, PRODUCT_VISIBILITY_PROJECTION)
    
    # Publication policy: not public -> same 404 as not found
    if not product or not product_is_publicly_visible(product):
        raise HTTPException(status_code=404, detail="Product not found")
    # The category SEO version is reported, never enforced on public visibility.
    # Condition 2: the product must have at least one active published listing
    # whose seller has verified GST, exactly like every other public read.
    from services.publication_eligibility import publicly_listed_product_ids
    if product["_id"] not in await publicly_listed_product_ids(db, [product["_id"]]):
        raise HTTPException(status_code=404, detail="Product not found")
    
    # Get available cities
    service = create_city_seo_service(db)
    cities = await service.get_available_cities_for_product(product["_id"])
    
    return {
        "product": {
            "_id": str(product["_id"]),
            "name": product.get("name"),
            "slug": product.get("slug")
        },
        "cities": cities,
        "totalCities": len(cities)
    }


MAX_SITEMAP_PAIRS = 50000  # Phase 1: explicit overflow bound for eligibility pairs
MAX_SITEMAP_PRODUCTS = 50000  # explicit overflow bound for sitemap product URLs


@api_router.get("/seo/sitemap-products")
async def get_sitemap_products():
    """Visible product slugs for the sitemap, independent of seller listings.

    Used only for product URLs. City, price and supplier URLs still come from
    /api/seo/sitemap-city-pages (grouped eligibility). /api/products is unchanged.
    """
    from services.sitemap_product_service import fetch_sitemap_products, SitemapProductOverflowError
    from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError, NetworkTimeout
    try:
        products = await fetch_sitemap_products(db, MAX_SITEMAP_PRODUCTS)
    except SitemapProductOverflowError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except (ConnectionFailure, ServerSelectionTimeoutError, NetworkTimeout):
        # Generic detail only: no connection string, host or stack trace is exposed.
        logger.error("sitemap-products: database unavailable")
        raise HTTPException(status_code=503, detail="Sitemap product data temporarily unavailable")
    return {"products": products, "totalProducts": len(products)}


@api_router.get("/seo/sitemap-city-pages")
async def get_sitemap_city_pages(
    max_cities: int = Query(20, ge=1, le=20),
    mode: str = Query("all", description="`all` = all products × TOP_CITIES; `seller-backed` = only pairs with active sellers"),
):
    """
    Returns (productSlug, citySlug) pairs for the sitemap.

    Modes:
      - `all` (default) — every eligible product-city pair: a product paired
        with a city only where supply genuinely exists there (seller-backed,
        with approved exclusions applied). New products do NOT get city URLs
        until they have eligible supply.
      - `seller-backed` — the legacy, tighter variant of the same idea, kept
        for callers that ask for it explicitly.
    """
    from services.seo_service import TOP_CITIES

    # ===== Mode: all — all active products × TOP_CITIES (scale SEO) =====
    if mode == "all":
        # Phase 1: only genuinely eligible product-city pairs (seller-backed,
        # approved exclusions, grouped in MongoDB). Overflow raises, never truncates.
        from services.city_eligibility_service import fetch_eligible_pairs, PairOverflowError
        cities_use = TOP_CITIES[:max_cities]
        try:
            eligible = await fetch_eligible_pairs(db, cities_use, MAX_SITEMAP_PAIRS)
        except PairOverflowError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

        pairs_out = [
            {
                "productSlug": e["productSlug"],
                "citySlug": e["citySlug"],
                "lastModified": e["lastModified"],
                "cityEligible": e["cityEligible"],
                "priceEligible": e["priceEligible"],
                "suppliersEligible": e["suppliersEligible"],
            }
            for e in eligible
        ]

        return {
            "pairs": pairs_out,
            "cities": cities_use,
            "totalPairs": len(pairs_out),
            "maxCities": max_cities,
            "mode": "all",
        }

    # ===== Mode: seller-backed — original behaviour =====
    # 1. Get top N cities by eligible seller volume (global).
    # Public policy: the listing must be active AND isActive true, and the seller
    # must satisfy all nine public conditions. Cities are ranked by DISTINCT eligible
    # sellers, never by listing rows, so a single prolific seller cannot inflate a
    # city into the sitemap.
    from services.publication_eligibility import publishable_seller_match
    top_cities_pipeline = [
        {"$match": {"status": "active", "isActive": True}},
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller"
        }},
        {"$unwind": "$seller"},
        {"$match": publishable_seller_match("seller")},
        # NOTE: this was the duplicate-key form {"$exists": True, "$ne": None, "$ne": ""}.
        # Python collapsed it to {"$ne": ""}, so a null city passed the filter and
        # produced a /in/null sitemap URL. $nin expresses both exclusions correctly.
        {"$match": {"seller.profile.city": {"$exists": True, "$nin": [None, ""]}}},
        {"$group": {
            "_id": {"$toLower": "$seller.profile.city"},
            "sellerIds": {"$addToSet": "$sellerId"}
        }},
        {"$set": {"sellerCount": {"$size": "$sellerIds"}}},
        {"$sort": {"sellerCount": -1}},
        {"$limit": max_cities}
    ]
    top_cities = await db.sellerListings.aggregate(top_cities_pipeline).to_list(max_cities)
    top_city_keys = [c["_id"] for c in top_cities]

    if not top_city_keys:
        return {"pairs": [], "cities": [], "totalPairs": 0}

    # 2. For products with active listings, get (productSlug, city) combinations that exist
    pairs_pipeline = [
        {"$match": {"status": "active", "isActive": True}},
        {"$lookup": {
            "from": "users",
            "localField": "sellerId",
            "foreignField": "_id",
            "as": "seller"
        }},
        {"$unwind": "$seller"},
        {"$match": publishable_seller_match("seller")},
        # See the duplicate-key note above: $nin is required to exclude both null and "".
        {"$match": {"seller.profile.city": {"$exists": True, "$nin": [None, ""]}}},
        {"$addFields": {
            "cityLower": {"$toLower": "$seller.profile.city"}
        }},
        {"$match": {"cityLower": {"$in": top_city_keys}}},
        {"$lookup": {
            "from": "products",
            "localField": "productId",
            "foreignField": "_id",
            "as": "product"
        }},
        {"$unwind": "$product"},
        {"$match": {
            "product.isActive": {"$ne": False},
            # $nin, not the duplicate-key {"$ne": None, "$ne": ""} form: that collapsed
            # to {"$ne": ""} and let a null slug through into a /products/null URL.
            "product.slug": {"$exists": True, "$nin": [None, ""]}
        }},
        {"$group": {
            "_id": {
                "productSlug": "$product.slug",
                "city": "$cityLower"
            },
            "updatedAt": {"$max": "$updatedAt"}
        }},
        {"$project": {
            "_id": 0,
            "productSlug": "$_id.productSlug",
            "city": "$_id.city",
            "updatedAt": 1
        }}
    ]
    pairs = await db.sellerListings.aggregate(pairs_pipeline).to_list(50000)

    # Format results
    formatted = []
    for p in pairs:
        city_slug = p["city"].strip().lower().replace(" ", "-")
        formatted.append({
            "productSlug": p["productSlug"],
            "citySlug": city_slug,
            "lastModified": p["updatedAt"].isoformat() if p.get("updatedAt") else None
        })

    return {
        "pairs": formatted,
        "cities": top_city_keys,
        "totalPairs": len(formatted),
        "maxCities": max_cities
    }


@api_router.get("/admin/seo/products/{product_id}/status")
async def admin_product_seo_status(product_id: str, admin: dict = Depends(require_admin)):
    """
    Admin-only: operational SEO status for one product (queue state, retries,
    last failure, validation errors, fingerprint freshness, category version).
    Read-only. No stack traces; the queue error text is the bounded, sanitized
    value stored by the worker.
    """
    from services.seo_status_service import admin_view, load_product_status_inputs
    try:
        oid = ObjectId(product_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid product ID")
    product, job, category = await load_product_status_inputs(db, oid)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return admin_view(product, job, category)


async def seo_reconciler_runtime_status():
    """Operational state of the automatic SEO reconciler, for the admin health route.

    Exists so a scheduler that did NOT start is *visible* rather than only a log line
    (which is all a config error produced before). Reports the resolved configuration,
    whether a scheduler is running in this process, and the durable cursor, so an
    operator can distinguish "disabled on purpose" from "failed to start" from
    "running but stuck" without reading backend logs. Counts and identifiers only:
    no job payloads, no seller data, no error text.
    """
    from services import seo_refresh_reconciler as _rec

    status = {
        "enabled": None,
        "configError": None,
        "note": None,
        "intervalSeconds": None,
        "batchSize": None,
        "running": _seo_reconciler_scheduler is not None and _seo_reconciler_scheduler.running,
        "startTaskPending": _seo_reconciler_start_task is not None
        and not _seo_reconciler_start_task.done(),
        "cursorPresent": None,
        "cursorAfterId": None,
        # Liveness: the last tick that reached a durable cursor write. Stale here
        # means the scheduler has stopped ticking.
        "lastTickAt": None,
        # Completeness: the last time a full sweep of the catalogue finished (cursor
        # wrapped). Fresh lastTickAt + stale lastPassAt = ticking, pass not finished.
        "lastPassAt": None,
        # Cross-instance coordination: which instance holds the tick lease, and when
        # it expires. Null owner means no instance is ticking (or none has yet).
        # Identifiers and timestamps only; no payloads, no seller data.
        "tickLeaseOwner": None,
        "tickLeaseExpiresAt": None,
    }
    try:
        enabled, interval, batch, note = seo_reconciler_settings()
        status.update({
            "enabled": enabled,
            "intervalSeconds": interval,
            "batchSize": batch,
            "note": note,
        })
    except SEOReconcilerConfigError as e:
        # A bad value means the scheduler never starts. Surface the reason here so it
        # cannot be missed by someone who never reads the startup log.
        status["configError"] = str(e)
    try:
        doc = await db[_rec.CURSOR_COLLECTION].find_one({"_id": _rec.CURSOR_KEY}) or {}
        after_id = doc.get("afterId")
        status["cursorPresent"] = after_id is not None
        status["cursorAfterId"] = str(after_id) if after_id is not None else None
        # lastPassAt is written only by a wrap. The older wrappedAt field carries the
        # same value, so documents written before lastPassAt existed still report.
        # ``or``, not a default argument: a document may carry ``lastPassAt: None``
        # while still holding the older ``wrappedAt`` value.
        passed = doc.get("lastPassAt") or doc.get("wrappedAt")
        status["lastPassAt"] = passed.isoformat() if isinstance(passed, datetime) else None
        ticked = doc.get("lastTickAt")
        status["lastTickAt"] = ticked.isoformat() if isinstance(ticked, datetime) else None
    except Exception as e:
        status["cursorError"] = type(e).__name__
    # The tick lease lives in the same collection. Reported separately so a failure
    # reading it cannot hide the cursor state above.
    try:
        if db is not None:
            lease = await db[_rec.LEASE_COLLECTION].find_one({"_id": _rec.LEASE_KEY})
            if lease:
                expires = lease.get("expiresAt")
                # The application client is built WITHOUT tz_aware (see the
                # AsyncIOMotorClient call above), so a datetime read back here is NAIVE
                # UTC while datetime.now(timezone.utc) is AWARE. Comparing them raises
                # TypeError, which the except below would turn into tickLeaseError --
                # reporting "no instance is ticking" for a perfectly healthy lease.
                # Normalise the stored value instead of changing the global client
                # configuration. Semantics are otherwise unchanged: only a lease that
                # is a datetime and not yet expired is reported as held.
                expires_utc = make_timezone_aware(expires)
                live = (
                    expires_utc is not None
                    and expires_utc > datetime.now(timezone.utc)
                )
                status["tickLeaseOwner"] = lease.get("owner") if live else None
                status["tickLeaseExpiresAt"] = (
                    expires.isoformat() if isinstance(expires, datetime) else None
                )
    except Exception as e:
        status["tickLeaseError"] = type(e).__name__
    return status


def _seoq_dedupe_block() -> dict:
    """The queue's index verdict, shaped like the startup record.

    The live verdict wins: ``_seo_refresh_index_status`` is written once by the startup
    task, so it would keep reporting a verdict for a database the queue has since
    re-verified. That global is only a fallback for the window before the first
    verification completes.
    """
    try:
        from services import seo_refresh_queue as seoq
        if db is not None:
            st = seoq.queue_availability(db)
            if st["state"] != seoq.STATE_UNKNOWN:
                return {
                    "status": st["indexStatus"],
                    "dedupeIndex": st["dedupeIndex"],
                    "conflictCount": st["conflictCount"],
                    "conflicts": st["conflicts"],
                    "error": st["error"],
                }
    except Exception as e:
        return {"status": "unknown", "dedupeIndex": None, "conflictCount": 0,
                "conflicts": [], "error": type(e).__name__}
    if _seo_refresh_index_status:
        return dict(_seo_refresh_index_status)
    return {"status": "unknown", "dedupeIndex": None, "conflictCount": 0,
            "conflicts": [], "error": None}


def _seoq_availability_payload() -> dict:
    """Queue availability for the admin health route. Read-only; safe when db is missing."""
    try:
        from services import seo_refresh_queue as seoq
        if db is None:
            return {
                "state": "unknown", "available": None, "indexStatus": "unknown",
                "reason": "database not connected", "verifiedAt": None,
                "conflictCount": 0, "conflicts": [],
            }
        st = seoq.queue_availability(db)
        return {
            "state": st["state"],
            "available": st["available"],
            "indexStatus": st["indexStatus"],
            "reason": st["reason"],
            "verifiedAt": st["verifiedAt"],
            "conflictCount": st["conflictCount"],
            "conflicts": st["conflicts"],
        }
    except Exception as e:
        return {
            "state": "unknown", "available": None, "indexStatus": "unknown",
            "reason": type(e).__name__, "verifiedAt": None,
            "conflictCount": 0, "conflicts": [],
        }


@api_router.get("/admin/seo/refresh-queue/health")
async def admin_seo_refresh_queue_health(admin: dict = Depends(require_admin)):
    """
    Admin-only aggregate queue health. Returns counts and ages only: no job
    payloads, no error text, no stack traces, no seller data.
    """
    from services.seo_refresh_queue import SEORefreshQueue
    from services.seo_refresh_worker import SEORefreshWorker  # noqa: F401
    queue = SEORefreshQueue(db)
    counts = await queue.status_counts()
    oldest = await queue.oldest_pending_at()
    oldest_age_seconds = None
    if oldest is not None:
        from datetime import timezone as _tz
        ts = oldest if oldest.tzinfo else oldest.replace(tzinfo=_tz.utc)
        oldest_age_seconds = int((datetime.now(_tz.utc) - ts).total_seconds())
    return {
        "counts": counts,
        "oldestPendingAgeSeconds": oldest_age_seconds,
        "workerRunning": _seo_refresh_worker is not None and _seo_refresh_worker.running,
        # Whether the queue is usable at all, whether deduplication is actually
        # enforced by the database, and if not, why. Read-only: nothing here repairs
        # the data, and nothing here changes availability.
        "availability": _seoq_availability_payload(),
        # Live verdict first, startup record as the early-boot fallback.
        "dedupeIndex": _seoq_dedupe_block(),
        "reconciler": await seo_reconciler_runtime_status(),
    }


@api_router.get("/admin/publication/health")
async def admin_publication_health(admin: dict = Depends(require_admin)):
    """
    Admin-only publication health. READ-ONLY.

    Returns the histogram of products by their first failing publication gate
    (seo_backfill.publication_ineligibility_reasons) and the current
    category-version coverage. Both are produced by
    services.publication_decision, the same decision every public surface uses,
    so this endpoint can explain a hidden product without reading code.
    Aggregates only: no product names, seller identities, payloads or error text.
    """
    from services.publication_decision import health_report

    return await health_report(db)


@api_router.post("/internal/seo/revalidate-product/{product_id}")
async def internal_revalidate_product_seo(product_id: str, request: Request):
    """
    Server-to-server: queue a PRODUCT SEO refresh. Token-gated (see
    services/seo_revalidation.py). Narrow by design: no paths, tags or caches.
    """
    from services.seo_revalidation import (
        HEADER_NAME, RevalidationRefused, check_token, parse_product_id,
    )
    from services.seo_refresh_queue import SEORefreshQueue, ENTITY_PRODUCT
    try:
        check_token(request.headers.get(HEADER_NAME))
        oid = parse_product_id(product_id)
    except RevalidationRefused as refusal:
        raise HTTPException(status_code=refusal.status, detail=refusal.reason)

    job = await SEORefreshQueue(db).enqueue(ENTITY_PRODUCT, str(oid), "manual_revalidate")
    if isinstance(job, dict) and job.get("deferred"):
        # The queue is unavailable: nothing was written. Say so instead of reporting
        # "queued" for a request that was only deferred.
        return {
            "queued": False, "deferred": True, "productId": str(oid),
            "status": job.get("status"), "reason": job.get("reason"),
        }
    return {"queued": True, "productId": str(oid), "status": job.get("status")}


@api_router.post("/admin/seo/bulk-regenerate")
async def admin_bulk_regenerate_seo(
    force: bool = Query(False, description="Regenerate even manually-edited SEO"),
    dry_run: bool = Query(False, description="Preview without writing"),
    admin: dict = Depends(require_admin),
):
    """
    Admin-only: Regenerate SEO (title/description/content) for products with
    seoVersion < SEO_VERSION OR weak content OR missing FAQ.

    Mirrors `scripts/update_seo_for_all_products.py` but runs against the
    backend's currently-connected MongoDB — so hitting this on the production
    API regenerates production data. Preserves `seoManuallyEdited` unless force=true.
    """
    from services.seo_service import seo_service, SEO_VERSION
    from datetime import datetime as _dt, timezone as _tz

    def needs_regen(product: dict) -> tuple[bool, str]:
        if force:
            return True, "force"
        if product.get("seoManuallyEdited"):
            return False, "manually edited"
        current_version = product.get("seoVersion", 0) or 0
        if current_version < SEO_VERSION:
            return True, f"seoVersion {current_version} < {SEO_VERSION}"
        title = product.get("seoTitle") or ""
        desc = product.get("seoDescription") or ""
        content = product.get("seoContent") or ""
        slug = product.get("slug") or ""
        # Same predicate the publication path uses. This endpoint used to keep
        # its own weaker rule (title <30 here, <50 in the worker; content <400
        # here, <600 there), so a product could be "fresh" for one caller and
        # stale for another.
        if seo_service.title_needs_regeneration(title):
            return True, "weak title"
        if not desc or len(desc) < 120:
            return True, "weak description"
        if not content:
            return True, "missing content"
        if seo_service.count_seo_content_words(content) < seo_service.SEO_CONTENT_WORD_MIN:
            return True, "short content"
        if "frequently asked" not in content.lower() and "faq" not in content.lower():
            return True, "missing FAQ"
        if not slug:
            return True, "missing slug"
        return False, "fresh"

    products = await db.products.find({"isActive": {"$ne": False}}).to_list(length=20000)
    existing_slugs = set(s for s in await db.products.distinct("slug") if s)

    updated = []
    skipped = 0
    reason_counts: dict = {}
    errors = 0

    for product in products:
        product_id = product["_id"]
        product_name = product.get("name", "Unknown")

        needs, reason = needs_regen(product)
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        if not needs:
            skipped += 1
            continue

        try:
            category = None
            if product.get("categoryId"):
                category = await db.categories.find_one({"_id": product["categoryId"]})
            category_name = category.get("name") if category else None

            # Seller stats for richer content. F1: seller_count is the
            # DISTINCT ELIGIBLE seller count (approved Phase 1 rules) so
            # stored copy can never bake in a raw listing count.
            from services.seller_stats_service import fetch_product_seller_stats
            seller_stats = await fetch_product_seller_stats(db, product_id)
            seller_count = seller_stats["sellerCount"]
            # Public policy for stored SEO copy: an eligible listing is active AND
            # isActive true AND its seller has users.gst.verified true. A paused
            # or unverified-seller listing must not set the advertised price or
            # contribute a city to the stored copy.
            from services.publication_eligibility import publishable_seller_match
            price_agg = await db.sellerListings.aggregate([
                {"$match": {"productId": product_id, "status": "active", "isActive": True}},
                {"$lookup": {
                    "from": "users", "localField": "sellerId",
                    "foreignField": "_id", "as": "seller"
                }},
                {"$unwind": "$seller"},
                {"$match": publishable_seller_match("seller")},
                {"$group": {
                    "_id": None,
                    "minPrice": {"$min": {"$min": "$pricingTiers.pricePerUnit"}},
                    "maxPrice": {"$max": {"$max": "$pricingTiers.pricePerUnit"}},
                }}
            ]).to_list(1)
            stats = price_agg[0] if price_agg else {}
            min_price = stats.get("minPrice")
            max_price = stats.get("maxPrice")

            # Available cities — the canonical eligibility source, so the stored
            # copy can only name cities with eligible supply. The previous version
            # read ``seller.profile.city`` directly (ignoring the legacy top-level
            # fallback and the canonical normalisation), so a seller whose city
            # lives in ``users.city`` was dropped here while the city endpoint and
            # the sitemap still served them.
            from services.city_eligibility_service import eligible_cities_for_product
            eligible_city_rows = await eligible_cities_for_product(db, product_id)
            eligible_city_rows = eligible_city_rows[:20]
            available_cities = [row["city"].title() for row in eligible_city_rows]

            # Remove own slug from uniqueness set so we don't append "-1"
            own_slug = product.get("slug")
            if own_slug and own_slug in existing_slugs:
                existing_slugs.discard(own_slug)

            new_slug = seo_service.generate_seo_slug(product_name, category_name, list(existing_slugs))
            new_title = seo_service.generate_seo_title(
                product_name, category_name, min_price=min_price, seller_count=seller_count
            )
            new_desc = seo_service.generate_seo_description(
                product_name, category_name, seller_count, min_price, max_price
            )
            new_content = seo_service.generate_seo_content(
                product_name, category_name,
                product.get("specifications", {}),
                product.get("description"),
                seller_count, available_cities,
                min_price=min_price, max_price=max_price
            )
            # Intent+city verdicts for the same cities, from the same aggregation.
            # Kept for callers that render internal links from the stored copy.
            city_intent_map = {
                row["city"]: row["intents"] for row in eligible_city_rows
            }

            if not dry_run:
                # Queue-only: this endpoint never writes SEO text, slug or validation
                # status. The SEO worker regenerates and validates from the current source
                # with its atomic guard. Previously APPROVED SEO stays public until a
                # successful worker run replaces it; a failed run leaves it untouched.
                # Manual SEO is never regenerated here (needs_regen returns False).
                from services.seo_refresh_queue import enqueue_for_product as _enq
                await _enq(db, product_id, "bulk_seo_regenerated")
                existing_slugs.add(own_slug or new_slug)

            updated.append({
                "name": product_name,
                "words": len(new_content.split()),
                "titleLen": len(new_title),
                "reason": reason,
            })
        except Exception as e:
            logger.error(f"[bulk-seo] Failed for {product_name}: {e}")
            errors += 1

    logger.info(
        f"[bulk-seo] Admin {admin.get('email')} triggered regen. "
        f"Updated={len(updated)} Skipped={skipped} Errors={errors} DryRun={dry_run} Force={force}"
    )

    return {
        "success": True,
        "targetVersion": SEO_VERSION,
        "totalProducts": len(products),
        "updated": len(updated),
        "skipped": skipped,
        "errors": errors,
        "reasonCounts": reason_counts,
        "dryRun": dry_run,
        "force": force,
        "sample": updated[:5],  # First 5 updates for verification
    }


# ================================================================
# MIGRATION ENDPOINT REMOVED - 2026-02-25
# The temporary populate-listing-locations-2024-temp endpoint
# has been removed for security. Never leave admin/migration
# endpoints publicly accessible.
# ================================================================

# @api_router.post("/admin/migrate/populate-listing-locations-2024-temp")
async def _REMOVED_admin_populate_listing_locations_temp(admin: dict = Depends(require_admin)):
    """
    TEMPORARY: One-time migration to populate city/state on sellerListings.
    
    SECURITY:
    - Admin-only access
    - Idempotent (only updates missing fields)
    - Must be removed immediately after execution
    
    DELETE THIS ENDPOINT AFTER RUNNING!
    """
    migration_start = datetime.now(timezone.utc)
    
    # Log migration attempt
    logger.warning(f"[MIGRATION] Admin {admin.get('email', 'unknown')} initiated listing location migration at {migration_start.isoformat()}")
    
    try:
        # Find only listings with missing city/state (idempotent)
        listings_to_update = await db.sellerListings.find({
            "$or": [
                {"city": {"$exists": False}},
                {"state": {"$exists": False}},
                {"city": None},
                {"state": None},
                {"city": ""},
                {"state": ""}
            ]
        }).to_list(None)
        
        total_listings = await db.sellerListings.count_documents({})
        
        logger.info(f"[MIGRATION] Found {len(listings_to_update)} listings needing update out of {total_listings} total")
        
        if not listings_to_update:
            return {
                "status": "success",
                "message": "No listings need updating. Migration already complete.",
                "processed": 0,
                "updated": 0,
                "skipped": total_listings,
                "timestamp": migration_start.isoformat()
            }
        
        # Collect unique seller IDs
        seller_ids = list(set(l.get("sellerId") for l in listings_to_update if l.get("sellerId")))
        
        # Batch fetch seller profiles
        seller_profiles = {}
        if seller_ids:
            sellers = await db.users.find(
                {"_id": {"$in": seller_ids}},
                {"profile.city": 1, "profile.state": 1}
            ).to_list(None)
            
            for s in sellers:
                profile = s.get("profile", {})
                seller_profiles[str(s["_id"])] = {
                    "city": profile.get("city"),
                    "state": profile.get("state")
                }
        
        # Build bulk operations
        from pymongo import UpdateOne
        operations = []
        updated_count = 0
        skipped_count = 0
        seller_not_found = 0
        
        for listing in listings_to_update:
            seller_id = str(listing.get("sellerId", ""))
            seller_info = seller_profiles.get(seller_id)
            
            if not seller_info:
                seller_not_found += 1
                continue
            
            # Only update if seller has location data
            if not seller_info.get("city") and not seller_info.get("state"):
                skipped_count += 1
                continue
            
            # Prepare update (only set non-empty values)
            update_fields = {"updatedAt": datetime.now(timezone.utc)}
            if seller_info.get("city"):
                update_fields["city"] = seller_info["city"]
            if seller_info.get("state"):
                update_fields["state"] = seller_info["state"]
            
            operations.append(UpdateOne(
                {"_id": listing["_id"]},
                {"$set": update_fields}
            ))
            updated_count += 1
        
        # Execute bulk write
        if operations:
            result = await db.sellerListings.bulk_write(operations, ordered=False)
            actual_modified = result.modified_count
        else:
            actual_modified = 0
        
        migration_end = datetime.now(timezone.utc)
        duration_ms = int((migration_end - migration_start).total_seconds() * 1000)
        
        # Log success
        logger.warning(f"[MIGRATION] COMPLETE - Admin: {admin.get('email')}, Updated: {actual_modified}, Skipped: {skipped_count}, SellerNotFound: {seller_not_found}, Duration: {duration_ms}ms")
        
        return {
            "status": "success",
            "message": f"Migration complete. Updated {actual_modified} listings.",
            "processed": len(listings_to_update),
            "updated": actual_modified,
            "skipped": skipped_count,
            "sellerNotFound": seller_not_found,
            "totalListings": total_listings,
            "durationMs": duration_ms,
            "timestamp": migration_start.isoformat(),
            "adminEmail": admin.get("email"),
            "reminder": "DELETE THIS ENDPOINT IMMEDIATELY AFTER VERIFYING SUCCESS"
        }
        
    except Exception as e:
        logger.error(f"[MIGRATION] FAILED - Admin: {admin.get('email')}, Error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Migration failed: {str(e)}")


# ================== MIGRATION ENDPOINT REMOVED ==================
# Endpoint was removed on 2026-02-25 for security
# ============================================================


@api_router.post("/admin/users/sync-firebase-mongo")
async def admin_sync_firebase_mongo_users(
    dry_run: bool = Query(
        True,
        description=(
            "Preview without writing. Defaults to true: pass dry_run=false to "
            "apply changes."
        ),
    ),
    admin: dict = Depends(require_admin),
):
    """
    Admin-only: Idempotent sync between Firebase Auth and MongoDB users.

    Fixes:
      - email, isEmailVerified, name pulled from Firebase (name only when missing locally).
      - Adds role "seller" for users with businessName OR active listings.
      - Sets isSeller and backfills sellerSlug (slugify(businessName)) for sellers.
      - isVerified is reset to gst.verified === true (never uses emailVerified).
      - Normalises status when missing or stale; NEVER removes accountStatus or
        isActive, which the public seller eligibility policy reads.

    Safe to call repeatedly. Dry-run (preview) is the default: pass
    ?dry_run=false to write.
    """
    from scripts.sync_firebase_mongo_users import sync_users

    try:
        summary = await sync_users(dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        logger.exception("User sync failed")
        raise HTTPException(status_code=500, detail=f"Sync failed: {exc}") from exc

    logger.info(
        "[USER SYNC] Admin=%s dry_run=%s summary=%s",
        admin.get("email"),
        dry_run,
        {k: v for k, v in summary.items() if k != "errors"},
    )
    return summary


# ================== ENTERPRISE MIGRATION ENDPOINTS ==================

@api_router.get("/admin/enterprise/status")
async def get_enterprise_migration_status(admin: dict = Depends(require_admin)):
    """Get current enterprise migration status."""
    from services.enterprise_migration import EnterpriseMigrationService
    
    migration_service = EnterpriseMigrationService(db)
    status = await migration_service.get_migration_status()
    
    return {
        "status": "ready" if status["migrationComplete"] else "pending",
        **status
    }


@api_router.post("/admin/enterprise/migrate")
async def run_enterprise_migration(admin: dict = Depends(require_admin)):
    """
    Run enterprise migration on all sellerListings.
    
    Creates:
    - productVariants for each unique attribute combination
    - searchableAttributes denormalized on listings
    - searchableText for full-text search
    """
    from services.enterprise_migration import EnterpriseMigrationService
    
    migration_service = EnterpriseMigrationService(db)
    results = await migration_service.run_full_migration()
    
    logger.info(f"Admin {admin['email']} ran enterprise migration: {results['migrated']} migrated, {results['skipped']} skipped")
    
    return {
        "message": "Enterprise migration complete",
        **results
    }


@api_router.post("/admin/enterprise/indexes")
async def create_enterprise_indexes(admin: dict = Depends(require_admin)):
    """Create enterprise indexes for optimized search."""
    from services.enterprise_migration import EnterpriseMigrationService
    
    migration_service = EnterpriseMigrationService(db)
    results = await migration_service.create_indexes()
    
    logger.info(f"Admin {admin['email']} created enterprise indexes: {results['created']}")
    
    return {
        "message": "Enterprise indexes created",
        **results
    }


# ================== MOUNT ROUTER ==================

# Include the api_router in the app
app.include_router(api_router)

# ================== ENTERPRISE PRODUCT ROUTER ==================
# Phase: Enterprise-grade product pages with structured search

from routers.enterprise_products import create_enterprise_product_router
enterprise_product_router = create_enterprise_product_router(db, require_admin)
app.include_router(enterprise_product_router, prefix="/api")

# Phase: Subscription Payment Router
from routers.subscription_payment_router import create_subscription_payment_router
subscription_payment_router = create_subscription_payment_router(db, get_current_user)
app.include_router(subscription_payment_router, prefix="/api")

# ================== B2B ADMIN ROUTER ==================
# Phase 1: Admin Foundation - Dynamic dropdowns, category settings, spec templates

from b2b_admin import create_b2b_admin_router
b2b_admin_router = create_b2b_admin_router(db, require_admin)
app.include_router(b2b_admin_router, prefix="/api")

# ================== SELLER PRODUCT ROUTER ==================
# Phase 2: Seller-controlled product management

from seller_products import create_seller_router
seller_router = create_seller_router(
    db, require_auth, require_verified_seller, require_seller_account=require_seller_account
)
app.include_router(seller_router, prefix="/api")

# ================== MANUFACTURER & REQUEST ROUTER ==================
# Product-Manufacturer-Seller model with admin-controlled data

from manufacturers import create_manufacturer_router
manufacturer_router = create_manufacturer_router(
    db, require_admin, require_auth, require_verified_seller, serialize_mongo_doc
)
app.include_router(manufacturer_router, prefix="/api")

# ================== QUOTATION ROUTER ==================
# Hybrid RFQ → Quote → WhatsApp → Acceptance System
# Quotation router — moved to business-tools prefix below

# ================== ADMIN ANALYTICS ROUTER ==================
# Marketplace Control Center - Admin only
from routers.admin_analytics_router import create_admin_analytics_router
admin_analytics_router = create_admin_analytics_router(db, require_admin)
app.include_router(admin_analytics_router, prefix="/api")

# ================== SELLER PERFORMANCE ROUTER ==================
# Seller Growth Optimization Console
from routers.seller_performance_router import create_seller_performance_router
seller_performance_router = create_seller_performance_router(db, get_current_user)
app.include_router(seller_performance_router, prefix="/api")

# ================== ADMIN GOVERNANCE ROUTER ==================
# Seller Governance & Abuse Monitoring
from routers.admin_governance_router import create_admin_governance_router
admin_governance_router = create_admin_governance_router(db, require_admin)
app.include_router(admin_governance_router, prefix="/api")

# ================== ADMIN SCHEMA SYNCHRONIZATION ROUTER ==================
# Centralized schema evolution: detect -> admin approval -> dry-run -> migrate.
# Mounted with the same require_admin guard as every other admin router.
from routers.schema_sync_router import create_schema_sync_router
schema_sync_router = create_schema_sync_router(db, require_admin)
app.include_router(schema_sync_router, prefix="/api")

# ================== ENTERPRISE SEARCH ROUTER ==================
# Intelligent search with unit normalization, synonyms, geo-filtering
from routers.enterprise_search_router import create_enterprise_search_router
enterprise_search_router = create_enterprise_search_router(db, require_admin=require_admin)
app.include_router(enterprise_search_router, prefix="/api")

# ================== REVIEWS ROUTER ==================
from routers.reviews import create_reviews_router
reviews_router = create_reviews_router(db, get_current_user)
app.include_router(reviews_router, prefix="/api")

# ================== RAW MATERIAL CALCULATOR ROUTER ==================
from routers.raw_material_router import create_raw_material_router
raw_material_router = create_raw_material_router(db, require_admin)
app.include_router(raw_material_router, prefix="/api/raw-materials")

# ================== CONFIGURABLE CALCULATOR ROUTER ==================
from routers.configurable_calculator import create_configurable_calculator_router
configurable_calculator_router = create_configurable_calculator_router(db)
app.include_router(configurable_calculator_router, prefix="/api/calculator")

# ================== SELLER WHATSAPP ROUTER ==================
from routers.seller_whatsapp_router import create_seller_whatsapp_router
seller_whatsapp_router = create_seller_whatsapp_router(db, require_verified_seller)
app.include_router(seller_whatsapp_router, prefix="/api")

# ================== SELLER CATALOG ROUTER ==================
from routers.seller_catalog_router import init_seller_catalog_routes
seller_catalog_router = init_seller_catalog_routes(db)
app.include_router(seller_catalog_router, prefix="/api")

# Business Tools Routers (RBAC, Employees, Buyers, Suppliers, Inventory)
from services.activity_log_service import ActivityLogService
activity_log_service = ActivityLogService(db)

from routers.business_tools_router import init_business_tools_router
business_tools_router = init_business_tools_router(db, verify_firebase_token, activity_log_service)
app.include_router(business_tools_router, prefix="/api/business-tools")

from routers.composite_products_router import init_composite_products_router
composite_products_router = init_composite_products_router(db, verify_firebase_token, activity_log_service)
app.include_router(composite_products_router, prefix="/api/business-tools")

from routers.inventory_router import init_inventory_router
inventory_router = init_inventory_router(db, verify_firebase_token, activity_log_service, composite_router=composite_products_router)
app.include_router(inventory_router, prefix="/api/business-tools")

from routers.invoice_router import init_invoice_router
invoice_router_bt = init_invoice_router(db, verify_firebase_token, activity_log_service, composite_router=composite_products_router)
app.include_router(invoice_router_bt, prefix="/api/business-tools")

from routers.reports_router import init_reports_router
reports_router = init_reports_router(db, verify_firebase_token)
app.include_router(reports_router, prefix="/api/business-tools")

from routers.activity_log_router import init_activity_log_router
activity_log_router = init_activity_log_router(db, verify_firebase_token)
app.include_router(activity_log_router, prefix="/api/business-tools")

from routers.po_router import init_po_router
po_router = init_po_router(db, verify_firebase_token, activity_log_service)
app.include_router(po_router, prefix="/api/business-tools")

from routers.pending_orders_router import init_pending_orders_router
pending_orders_router = init_pending_orders_router(db, verify_firebase_token, serialize_doc)
app.include_router(pending_orders_router, prefix="/api/business-tools")


from routers.analytics_router import init_analytics_router
analytics_router = init_analytics_router(db, verify_firebase_token)
app.include_router(analytics_router, prefix="/api/business-tools")

from routers.home_router import init_home_router
home_router = init_home_router(db, verify_firebase_token)
app.include_router(home_router, prefix="/api/business-tools")

from routers.export_import_router import init_export_import_router
export_import_router = init_export_import_router(db, verify_firebase_token)
app.include_router(export_import_router, prefix="/api/business-tools")

from routers.product_share_router import init_product_share_router, init_public_doc_router
product_share_router = init_product_share_router(db, verify_firebase_token)
app.include_router(product_share_router, prefix="/api/business-tools")
public_doc_router = init_public_doc_router(db)
app.include_router(public_doc_router, prefix="/api")

# ── Referral Router ──
from routers.referral_router import init_referral_router
referral_router = init_referral_router(db, verify_firebase_token)
app.include_router(referral_router, prefix="/api")

# Wire referral commission recorder into invoice router
invoice_router_bt.referral_commission_recorder = referral_router.record_referral_commission


# ── Quotation Router ──
from routers.quotation_router import init_quotation_router
quotation_router = init_quotation_router(db, verify_firebase_token)
app.include_router(quotation_router, prefix="/api/business-tools")

# ── Socket.IO for real-time access sync ──
import socketio as _socketio
sio = _socketio.AsyncServer(
    async_mode='asgi',
    cors_allowed_origins=[
        "https://www.udyogconnect.in",
        "https://udyogconnect.in",
        "https://midconnect-ten.vercel.app",
        "https://midconnect.vercel.app",
        "https://midconnect.onrender.com",
        "https://midconnect-git-main.vercel.app",
        "http://localhost:3000",
        "http://localhost:3001",
    ],
    cors_credentials=True,
    logger=False,
    engineio_logger=False,
)

@sio.event
async def connect(sid, environ):
    logger.info(f"Socket.IO client connected: {sid}")

@sio.event
async def disconnect(sid):
    logger.info(f"Socket.IO client disconnected: {sid}")

@sio.event
async def join_user_room(sid, data):
    """Client sends their user ID to join a personal room for access updates."""
    user_id = data.get("userId", "")
    if user_id:
        sio.enter_room(sid, f"user_{user_id}")
        logger.info(f"Socket.IO: {sid} joined room user_{user_id}")

# Mount Socket.IO as a sub-application
# Socket.IO ASGI wrapping is done at the end of the file (combined_app)

# ── Employee Management Router (Enhanced) ──
from routers.employee_mgmt_router import init_employee_mgmt_router
from utils.permissions import resolve_seller_id as _resolve_seller_id
employee_mgmt_router = init_employee_mgmt_router(db, verify_firebase_token, _resolve_seller_id, sio)
app.include_router(employee_mgmt_router, prefix="/api/business-tools")

from routers.automation_router import init_automation_router
automation_router = init_automation_router(db, verify_firebase_token)
app.include_router(automation_router, prefix="/api/business-tools")

from routers.panel_router import init_panel_router
panel_router = init_panel_router(db, verify_firebase_token, automation_executor=automation_router.execute_automation)
app.include_router(panel_router, prefix="/api/business-tools")

# Wire automation executor into system module routers (initialized earlier)
invoice_router_bt.automation_executor = automation_router.execute_automation







# ================== ROOT HEALTH CHECK (for Render/Cloud providers) ==================
# This responds at "/" for platforms that check root path for health
# @app.get("/")
# async def root_health():
#     """Root health check for cloud providers like Render"""
#     return {"status": "healthy", "service": "B2B Marketplace API"}

@app.get("/health")
async def root_health_alt():
    """Alternative root health check endpoint - Used by UptimeRobot/external monitors"""
    return {
        "status": "ok",
        "service": "midconnect-api",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "uptime": "active"
    }

# ================== APP EVENTS ==================

# ---------------------------------------------------------------- SEO reconciler config
# One place parses and validates the reconciler switches, so startup can report a bad
# value clearly instead of starting a scheduler with a guessed interval or batch size.

SEO_RECONCILER_ENABLE_VALUES = ("true", "1", "yes", "on")
SEO_RECONCILER_DISABLE_VALUES = ("false", "0", "no", "off")

# Batch ceiling comes from the reconciler itself (reconcile() rejects > 1000 and the
# documented operational cap is 200); kept as an explicit constant so the boundary is
# testable and the message names it.
SEO_RECONCILER_MIN_BATCH = 1
SEO_RECONCILER_MAX_BATCH = 200
SEO_RECONCILER_DEFAULT_INTERVAL = 300.0
SEO_RECONCILER_DEFAULT_BATCH = 200


class SEOReconcilerConfigError(ValueError):
    """An SEO reconciler setting is unusable; the scheduler must not start."""


def parse_seo_reconciler_enabled(raw):
    """Return (enabled, note) for SEO_RECONCILER_ENABLED.

    Unset or blank means enabled. Recognised true/false words are honoured. An
    unrecognised value is enabled AND returns a warning note, because leaving version
    migration switched off by a typo is the more damaging failure: it would silently
    stop every future SEO_VERSION release from applying.
    """
    value = ("" if raw is None else str(raw)).strip().lower()
    if value == "":
        return True, None
    if value in SEO_RECONCILER_ENABLE_VALUES:
        return True, None
    if value in SEO_RECONCILER_DISABLE_VALUES:
        return False, None
    return True, (
        f"SEO_RECONCILER_ENABLED={raw!r} is not recognised; expected one of "
        f"{SEO_RECONCILER_ENABLE_VALUES + SEO_RECONCILER_DISABLE_VALUES}. "
        f"Defaulting to ENABLED."
    )


def _parse_positive_float(name, raw, default):
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise SEOReconcilerConfigError(
            f"{name}={raw!r} is not a number; expected a value greater than 0."
        ) from None
    # ``float("inf")``/``float("nan")`` parse but are not a usable interval: an
    # infinite delay never ticks and a NaN timeout is undefined. Reject both.
    if not math.isfinite(value) or not (value > 0):
        raise SEOReconcilerConfigError(
            f"{name}={raw!r} must be a finite number greater than 0 (got {value})."
        )
    return value


def _parse_bounded_int(name, raw, default, minimum, maximum):
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise SEOReconcilerConfigError(
            f"{name}={raw!r} is not an integer; expected {minimum}..{maximum}."
        ) from None
    if not (minimum <= value <= maximum):
        raise SEOReconcilerConfigError(
            f"{name}={raw!r} is outside {minimum}..{maximum} (got {value})."
        )
    return value


def seo_reconciler_settings(environ=None):
    """Validated (enabled, interval, batch) from the environment.

    Raises SEOReconcilerConfigError when a supplied value is unusable. Interval and
    batch size are validated even when the scheduler is disabled, so a bad value is
    reported at startup rather than at the moment someone re-enables the feature.
    """
    source = os.environ if environ is None else environ
    enabled, note = parse_seo_reconciler_enabled(source.get("SEO_RECONCILER_ENABLED"))
    interval = _parse_positive_float(
        "SEO_RECONCILER_INTERVAL_SECONDS",
        source.get("SEO_RECONCILER_INTERVAL_SECONDS"),
        SEO_RECONCILER_DEFAULT_INTERVAL,
    )
    batch = _parse_bounded_int(
        "SEO_RECONCILER_BATCH_SIZE",
        source.get("SEO_RECONCILER_BATCH_SIZE"),
        SEO_RECONCILER_DEFAULT_BATCH,
        SEO_RECONCILER_MIN_BATCH,
        SEO_RECONCILER_MAX_BATCH,
    )
    return enabled, interval, batch, note


def _seo_reconciler_lifecycle():
    """Return (lock, shutdown_event) for the scheduler, created on first use.

    Both primitives are built lazily on the running loop rather than at import time,
    so this module can be imported outside an event loop (as tests and some
    deployment tooling do). Creation happens between two statements with no await,
    so it cannot interleave with another coroutine.
    """
    global _seo_reconciler_lifecycle_lock, _seo_reconciler_shutdown
    if _seo_reconciler_lifecycle_lock is None:
        _seo_reconciler_lifecycle_lock = asyncio.Lock()
    if _seo_reconciler_shutdown is None:
        _seo_reconciler_shutdown = asyncio.Event()
    return _seo_reconciler_lifecycle_lock, _seo_reconciler_shutdown


async def _discard_seo_reconciler_scheduler(scheduler):
    """Tear down a scheduler whose start() failed or was cancelled.

    Note on ``shield``: ``asyncio.shield()`` does **not** make the inner coroutine
    immune to cancellation. It only means that a cancellation of *this* coroutine is
    not forwarded to the inner one -- the inner coroutine keeps running on the loop.
    Two guarantees follow, and no more:

      * if this coroutine is cancelled while the teardown is running, the teardown is
        not interrupted; it continues to completion in the background;
      * this coroutine returns (or raises) without waiting for that to happen, so a
        caller can observe a cleared reference while the scheduler is still stopping.

    In practice both callers cancel only through shutdown (see
    ``stop_seo_reconciler_scheduler``), which awaits the scheduler's own ``stop()``
    before returning, so the teardown is not left running past the lifecycle; this
    helper makes no stronger promise than the one documented above.
    """
    global _seo_reconciler_scheduler
    try:
        await asyncio.shield(scheduler.stop())
    except asyncio.CancelledError:
        logger.warning(
            "SEO reconciler scheduler cleanup interrupted by a second cancellation"
        )
    except Exception as e:
        logger.warning(
            "SEO reconciler scheduler cleanup failed: %s: %s", type(e).__name__, e
        )
    finally:
        if _seo_reconciler_scheduler is scheduler:
            _seo_reconciler_scheduler = None


async def start_seo_reconciler_scheduler(delay_seconds: float = 8):
    """Start the reconciler scheduler once per application lifecycle.

    Runs as a tracked background task so shutdown can await or cancel it. Startup is
    non-blocking: the 8 second delay happens first, so the server is already serving
    requests before any of this runs.

    Configuration is validated after the delay and before the scheduler is created,
    so a bad value is reported by the startup task rather than at import time.

    The stop path can never observe a half-initialised scheduler: the creation,
    ``start()`` and the shutdown check all happen while holding the lifecycle lock,
    and ``stop_seo_reconciler_scheduler()`` acquires that same lock before stopping.
    """
    global _seo_reconciler_scheduler
    await asyncio.sleep(delay_seconds)

    lock, shutdown = _seo_reconciler_lifecycle()
    if shutdown.is_set():
        logger.info("SEO reconciler scheduler not started: application is shutting down")
        return

    try:
        from services.seo_refresh_reconciler import SEOReconcilerScheduler
    except Exception as e:
        logger.warning(f"SEO reconciler scheduler not started: {type(e).__name__}")
        return

    # Read the environment at the moment of starting, so an operator can still see the
    # reason in the log even when the process booted with defaults.
    try:
        enabled, interval, batch, note = seo_reconciler_settings()
    except SEOReconcilerConfigError as e:
        logger.error(f"SEO reconciler scheduler NOT started: {e}")
        return
    if note:
        logger.warning(note)
    if not enabled:
        logger.info("SEO reconciler scheduler disabled (SEO_RECONCILER_ENABLED)")
        return
    if db is None:
        logger.warning("SEO reconciler scheduler not started: database not connected")
        return

    async with lock:
        # Re-check under the lock: shutdown may have begun while this coroutine was
        # waiting for it, and a cancelled sibling may already have created one.
        if shutdown.is_set():
            logger.info("SEO reconciler scheduler not started: application is shutting down")
            return
        if _seo_reconciler_scheduler is not None:
            logger.info(
                "SEO reconciler scheduler already started; not starting a second instance"
            )
            return

        try:
            scheduler = SEOReconcilerScheduler(db, interval=interval, batch_size=batch)
        except Exception as e:
            logger.error(f"SEO reconciler scheduler NOT started: {type(e).__name__}: {e}")
            return

        # Publish before awaiting start(): the reference is visible to shutdown the
        # moment the object exists, so there is no window in which a live scheduler is
        # unreachable. The lock is what prevents a concurrent stop() acting on it
        # mid-initialisation.
        _seo_reconciler_scheduler = scheduler
        try:
            await scheduler.start()
        except asyncio.CancelledError:
            # Shutdown cancelled this task while start() was still running. Tear down
            # whatever was created, then let the cancellation propagate. The cleanup
            # runs as a tracked task, and shutdown awaits it, so cancelling us again
            # cannot abandon it.
            logger.warning(
                "SEO reconciler scheduler start cancelled during initialisation; cleaning up"
            )
            await _discard_seo_reconciler_scheduler(scheduler)
            raise
        except Exception as e:
            await _discard_seo_reconciler_scheduler(scheduler)
            logger.error(f"SEO reconciler scheduler NOT started: {type(e).__name__}: {e}")
            return

        logger.info(
            "SEO reconciler scheduler running (interval=%ss, batch_size=%s)",
            interval, batch,
        )


@app.on_event("startup")
async def startup_db_client():
    """Initialize database connection on startup"""
    global client, db, mongo_connected
    logger.info("Application starting up...")

    # Seed referral plan configuration on the active FastAPI event loop.
    try:
        await referral_router.initialize_plan_config()
        logger.info("Referral plan configuration initialized")
    except Exception as e:
        logger.warning(
            f"Could not initialize referral plan configuration: {type(e).__name__}"
        )

    # The Motor client already exists from import time (required by the
    # module-level router wiring above) and binds to THIS serving loop at its
    # first operation (see the NOTE above); it must never be created twice.
    logger.info("✅ Application ready to receive requests")
    
    # IMPORTANT: Don't block startup waiting for MongoDB operations
    # These can run in the background after the server is accepting connections
    # This allows Render to detect the HTTP port quickly
    
    async def run_enterprise_integrity_check():
        """Run enterprise data integrity check in background"""
        await asyncio.sleep(3)
        try:
            from utils.startup_integrity_check import run_startup_integrity_check
            results = await run_startup_integrity_check(db)
            if not results["passed"]:
                logger.error("🚨 ENTERPRISE DATA INTEGRITY CHECK FAILED - Review errors above")
        except Exception as e:
            logger.warning(f"⚠️ Could not run integrity check: {e}")
    
    # Start integrity check in background
    asyncio.create_task(run_enterprise_integrity_check())

    async def initialize_seo_refresh_queue_indexes():
        """Create the SEO refresh queue indexes independently of the worker.

        The partial unique index on ``dedupeKey`` is what makes queue deduplication a
        database guarantee. It used to be created only inside ``SEORefreshWorker.start()``,
        so a worker that failed to start left the queue with no unique index at all and
        deduplication silently degraded to a race-prone find-then-insert.

        This runs on every boot, whether or not the worker is enabled, and never
        raises: a failure is logged and published through the admin health route. It
        does not modify any job row -- existing duplicate open jobs are reported, not
        cleaned up, because silently rewriting the queue could drop a real request.
        """
        global _seo_refresh_index_status
        try:
            from services.seo_refresh_queue import SEORefreshQueue
            if db is None:
                _seo_refresh_index_status = {
                    "status": "failed", "error": "database not connected",
                    "dedupeIndex": False, "conflictCount": 0, "conflicts": [],
                }
                logger.warning("SEO refresh queue indexes NOT created: database not connected")
                return
            # verify_indexes() is single-flight per database and is the same call the
            # worker makes, so startup and worker startup cannot race and no job can be
            # processed before the unique index is confirmed.
            from services import seo_refresh_queue as _seoq
            status = await _seoq.verify_indexes(db)
            _seo_refresh_index_status = status
            if status["status"] == "created":
                logger.info("SEO refresh queue indexes ready (unique dedupe index present)")
            elif status["status"] == "duplicates":
                logger.error(
                    "SEO refresh queue UNIQUE DEDUPE INDEX NOT CREATED: %s duplicate open "
                    "dedupeKey group(s) already exist. Deduplication is NOT enforced by the "
                    "database until they are resolved manually; no rows were modified. "
                    "See GET /api/admin/seo/refresh-queue/health -> dedupeIndex.",
                    status["conflictCount"],
                )
            else:
                logger.error("SEO refresh queue indexes NOT created: %s", status["error"])
        except Exception as e:
            _seo_refresh_index_status = {
                "status": "failed", "error": f"{type(e).__name__}: {e}",
                "dedupeIndex": False, "conflictCount": 0, "conflicts": [],
            }
            logger.warning(f"SEO refresh queue indexes not created: {type(e).__name__}")

    asyncio.create_task(initialize_seo_refresh_queue_indexes())

    async def start_seo_refresh_worker():
        """Persistent SEO refresh queue worker (one per process, never blocks startup)."""
        global _seo_refresh_worker
        await asyncio.sleep(4)
        try:
            from services.seo_refresh_worker import SEORefreshWorker
            if _seo_refresh_worker is None and db is not None:
                _seo_refresh_worker = SEORefreshWorker(db)
                await _seo_refresh_worker.start()
        except Exception as e:
            logger.warning(f"⚠️ SEO refresh worker not started: {type(e).__name__}")

    asyncio.create_task(start_seo_refresh_worker())

    # SEO reconciler scheduler: ON by default so releasing a new SEO_VERSION applies
    # itself with no script and no manual database update. Set
    # SEO_RECONCILER_ENABLED to false/0/no/off to switch it off entirely.
    #
    # Safety of running it by default:
    #   * it never writes product documents - it only enqueues into the existing
    #     seo_refresh_jobs queue, which the worker consumes with its own retry,
    #     lease-recovery and deduplication rules;
    #   * each tick is bounded (batch of 200, at most 500 enqueues) and resumes from
    #     a durable cursor, so it cannot scan or enqueue the catalogue at once;
    #   * it starts after a delay in a background task and never blocks startup;
    #   * it does not read or influence product visibility in any way.
    #
    # Nothing is started here: this only schedules the delayed startup task, so
    # startup stays non-blocking. The configuration is validated inside that task,
    # after the 8 second delay and before the scheduler is created; a misconfigured
    # value is logged and the scheduler is simply not created, so it is never started
    # with a guessed interval or batch size.
    global _seo_reconciler_start_task
    _seo_reconciler_start_task = asyncio.create_task(start_seo_reconciler_scheduler())
    
    async def initialize_smart_search():
        """Initialize smart search cache in background"""
        await asyncio.sleep(2)
        try:
            from services.smart_search_service import initialize_smart_search_cache
            await initialize_smart_search_cache(db)
        except Exception as e:
            logger.warning(f"⚠️ Could not initialize smart search cache: {e}")
    
    # Start smart search cache initialization in background
    asyncio.create_task(initialize_smart_search())
    
    async def create_indexes_in_background():
        """Create indexes in background to not block startup"""
        # Wait for server to be fully ready and detected by platform
        await asyncio.sleep(5)
        
        logger.info("Starting background index creation...")
        
        async def safe_create_index(collection, keys, index_name="", **kwargs):
            """Safely create an index, logging warnings on failure but not crashing"""
            try:
                await collection.create_index(keys, **kwargs)
                return True
            except Exception as e:
                logger.warning(f"⚠️ Index creation warning for {index_name or str(keys)}: {e}")
                return False
        
        async def safe_drop_index(collection, index_name):
            """Safely drop an index if it exists"""
            try:
                await collection.drop_index(index_name)
                logger.info(f"Dropped old index: {index_name}")
                return True
            except Exception:
                # Index doesn't exist or other error - that's fine
                return False
        
        await safe_create_index(db.sellerListings, [("status", 1), ("isActive", 1)], "sellerListings_status", background=True)
        await safe_create_index(db.sellerListings, [("productId", 1)], "sellerListings_productId", background=True)
        await safe_create_index(db.sellerListings, [("sellerId", 1)], "sellerListings_sellerId", background=True)
        await safe_create_index(db.sellerListings, [("productId", 1), ("status", 1), ("isActive", 1)], "sellerListings_compound", background=True)
        
        # products indexes
        await safe_create_index(db.products, [("categoryId", 1)], "products_categoryId", background=True)
        await safe_create_index(db.products, [("slug", 1)], "products_slug", unique=True, sparse=True, background=True)
        # Claim-generation fence (SEO worker). The queue reads the highest published fence
        # before every claim to guarantee that a new claim outranks it; sparse because only
        # products the SEO worker has touched carry the field, and descending because the
        # read wants the maximum. Without this the floor read is a collection scan per claim.
        await safe_create_index(db.products, [("seoClaimSeq", -1)], "products_seoClaimSeq_desc", sparse=True, background=True)
        await safe_create_index(db.products, [("name", "text")], "products_name_text", background=True)
        
        # users indexes - FIXED: Use partialFilterExpression for firebaseUid
        # This allows multiple users with null firebaseUid while enforcing uniqueness for valid values
        # First, drop the old problematic index if it exists
        await safe_drop_index(db.users, "firebaseUid_1")
        await safe_create_index(
            db.users, 
            [("firebaseUid", 1)], 
            "firebaseUid_1",
            unique=True, 
            background=True,
            partialFilterExpression={
                "firebaseUid": {"$type": "string"}
            }
        )
        await safe_create_index(db.users, [("email", 1)], "users_email", background=True)
        await safe_create_index(db.users, [("isSeller", 1), ("sellerStatus", 1)], "users_seller", background=True)
        
        # categories indexes
        await safe_create_index(db.categories, [("slug", 1)], "categories_slug", unique=True, sparse=True, background=True)
        
        # inquiries indexes
        await safe_create_index(db.inquiries, [("sellerId", 1)], "inquiries_sellerId", background=True)
        await safe_create_index(db.inquiries, [("buyerId", 1)], "inquiries_buyerId", background=True)
        await safe_create_index(db.inquiries, [("createdAt", -1)], "inquiries_created_at", background=True)
        
        # NEW ARCHITECTURE: Index for unverified user cleanup
        await safe_create_index(
            db.users, 
            [("isEmailVerified", 1), ("verificationDeadline", 1)], 
            "users_verification_cleanup",
            background=True
        )
        
        # ARCHITECTURAL FIX: Indexes for Product ↔ SpecTemplate relationship
        await safe_create_index(
            db.products,
            [("specTemplateIds", 1)],
            "products_specTemplateIds",
            background=True
        )
        await safe_create_index(
            db.specTemplates,
            [("categoryId", 1)],
            "specTemplates_categoryId",
            background=True
        )
        await safe_create_index(
            db.specTemplates,
            [("categoryId", 1), ("isActive", 1)],
            "specTemplates_category_active",
            background=True
        )
        
        logger.info("✅ Database indexes creation completed")
    
    async def cleanup_unverified_users_task():
        """
        STEP 5 - AUTO CLEANUP UNVERIFIED USERS
        
        Background task that runs every hour to clean up:
        - MongoDB users with isEmailVerified=false and past verificationDeadline
        - Corresponding Firebase users
        
        This ensures:
        - No orphan Firebase accounts
        - No Mongo-Firebase mismatch
        - Clean re-registration
        """
        while True:
            try:
                # Wait 1 hour between runs
                await asyncio.sleep(3600)  # 3600 seconds = 1 hour
                
                logger.info("🧹 Starting cleanup of unverified users...")
                
                now = datetime.now(timezone.utc)
                
                # Find expired unverified users
                expired_users = db.users.find({
                    "isEmailVerified": False,
                    "verificationDeadline": {"$lt": now}
                })
                
                deleted_count = 0
                
                async for user in expired_users:
                    try:
                        firebase_uid = user.get("firebaseUid")
                        email = user.get("email", "unknown")
                        
                        # Delete from Firebase first
                        if firebase_uid and firebase_initialized:
                            try:
                                firebase_auth.delete_user(firebase_uid)
                                logger.info(f"🧹 Deleted Firebase user: {email}")
                            except Exception as fb_err:
                                # Firebase user might not exist
                                logger.warning(f"⚠️ Could not delete Firebase user {email}: {fb_err}")
                        
                        # Delete from MongoDB
                        await db.users.delete_one({"_id": user["_id"]})
                        logger.info(f"🧹 Deleted expired unverified user: {email}")
                        deleted_count += 1
                        
                    except Exception as user_err:
                        logger.error(f"Error cleaning up user {user.get('email', 'unknown')}: {user_err}")
                
                if deleted_count > 0:
                    logger.info(f"🧹 Cleanup complete: {deleted_count} unverified users removed")
                    
            except Exception as e:
                logger.error(f"Error in cleanup_unverified_users_task: {e}")
    
    # Schedule index creation to run in background, don't await it
    asyncio.create_task(create_indexes_in_background())
    
    # Schedule cleanup task to run in background
    asyncio.create_task(cleanup_unverified_users_task())


async def stop_seo_reconciler_scheduler():
    """Cancel the delayed-start task, then stop the scheduler, then close the door.

    Ordering is what makes this safe against startup:
      1. The shutdown event is set FIRST, so a start() still sleeping, waiting for the
         lifecycle lock, or about to create a scheduler gives up instead of producing
         one that nobody will stop.
      2. The tracked start task is cancelled and awaited, so its cancellation cleanup
         (which stops any partially initialised scheduler) has fully run.
      3. Only then is the lifecycle lock acquired and the scheduler stopped. Because
         start() performs creation and start() itself under that same lock, the
         scheduler stopped here is always either fully started or already gone --
         never half-way through its own initialisation.

    Safe to call repeatedly: a second call sets the same event, finds no task and no
    scheduler, and returns.
    """
    global _seo_reconciler_scheduler, _seo_reconciler_start_task
    lock, shutdown = _seo_reconciler_lifecycle()

    # 1. Refuse any future start, including one currently waiting for the lock.
    shutdown.set()

    # 2. Cancel and await the tracked startup task.
    task = _seo_reconciler_start_task
    _seo_reconciler_start_task = None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:  # never let a startup failure break shutdown
            logger.warning(
                "SEO reconciler start task raised during shutdown: %s", type(e).__name__
            )

    # 3. Stop whatever is left, now that no startup can be in flight.
    async with lock:
        scheduler = _seo_reconciler_scheduler
        _seo_reconciler_scheduler = None
        if scheduler is not None:
            await scheduler.stop()


@app.on_event("shutdown")
async def shutdown_db_client():
    """Close database connection on shutdown"""
    global client, db, mongo_connected, _seo_refresh_worker
    await stop_seo_reconciler_scheduler()
    if _seo_refresh_worker is not None:
        await _seo_refresh_worker.stop()
        _seo_refresh_worker = None
    if client is not None:
        client.close()
    client = None
    db = None
    mongo_connected = False
    logger.info("Application shut down")


# ================== SOCKET.IO ASGI WRAPPER ==================
# Wrap FastAPI app with Socket.IO to avoid duplicate CORS headers.
# Socket.IO handles /api/socket.io/* requests directly (with its own CORS).
# All other requests pass through to FastAPI (with CORSMiddleware).
# Reassign to `app` so uvicorn server:app works on all platforms (Render, etc.)
_fastapi_app = app
app = _socketio.ASGIApp(sio, other_asgi_app=_fastapi_app, socketio_path='api/socket.io')
