import os
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv
# Reload trigger comment v4
load_dotenv()
from google import genai
from google.genai import types
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from api.meta import router as meta_router
from api.auth import router as auth_router
from api.whatsapp import router as whatsapp_router
from api.calendar import router as calendar_router
from api.superadmin import router as superadmin_router
import uuid
import shutil

app = FastAPI(title="SriKrish AI Backend", version="1.0.0")

# Configure CORS so the Next.js frontend can communicate with it
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:3001"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(meta_router, prefix="/api/meta", tags=["Meta API"])
app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
app.include_router(whatsapp_router, prefix="/api/whatsapp", tags=["WhatsApp"])
app.include_router(calendar_router, prefix="/api/calendar", tags=["Calendar"])
app.include_router(superadmin_router, prefix="/api/superadmin", tags=["Super Admin"])

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from db.database import get_db, engine
from db.schema import Base, MetaAccount, Campaign, User, AuditLog, Tenant, MediaAsset
from api.meta import publish_to_facebook, PublishRequest
from utils.storage import upload_to_gcs
from core.tasks import dispatch_scheduled_campaign_task
import datetime

from sqlalchemy import text

# Ensure tables are created
Base.metadata.create_all(bind=engine)

# Auto-migrate missing columns for existing SQLite DB files
with engine.connect() as conn:
    try:
        conn.execute(text("ALTER TABLE tenants ADD COLUMN timezone VARCHAR DEFAULT 'Asia/Kolkata'"))
        conn.commit()
    except Exception:
        pass  # Column already exists or table freshly created
    try:
        conn.execute(text("ALTER TABLE tenants ADD COLUMN brand_logo_url VARCHAR"))
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute(text("ALTER TABLE media_assets ADD COLUMN ai_tags VARCHAR"))
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute(text("ALTER TABLE media_assets ADD COLUMN ai_description VARCHAR"))
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute(text("ALTER TABLE campaigns ADD COLUMN publish_to_facebook BOOLEAN DEFAULT 1"))
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute(text("ALTER TABLE campaigns ADD COLUMN publish_to_instagram BOOLEAN DEFAULT 0"))
        conn.commit()
    except Exception:
        pass
    try:
        conn.execute(text("ALTER TABLE campaigns ADD COLUMN format VARCHAR DEFAULT 'post'"))
        conn.commit()
    except Exception:
        pass

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "assets")
os.makedirs(UPLOAD_DIR, exist_ok=True)

TEMP_UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "temp_assets")
os.makedirs(TEMP_UPLOAD_DIR, exist_ok=True)

@app.get("/api/temp_assets/raw/{filename}")
def get_temp_asset(filename: str):
    file_path = os.path.join(TEMP_UPLOAD_DIR, filename)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Temp asset not found")
    from fastapi.responses import FileResponse
    return FileResponse(file_path)


@app.get("/api/proxy-image")
def proxy_image(url: str):
    """Server-side image proxy. Downloads an external image and serves it
    with CORS headers so the browser canvas can draw it without taint."""
    import requests as req_lib
    from fastapi.responses import Response
    try:
        r = req_lib.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        content_type = r.headers.get("Content-Type", "image/jpeg")
        return Response(
            content=r.content,
            media_type=content_type,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "public, max-age=86400",
            },
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to proxy image: {e}")



def infer_timezone_from_location(location_str: Optional[str]) -> str:
    """Infer IANA timezone string from location string or default to Asia/Kolkata."""
    if not location_str:
        return "Asia/Kolkata"
    
    loc = location_str.lower()
    if any(k in loc for k in ["bangalore", "bengaluru", "karnataka", "india", "mumbai", "delhi", "chennai", "hyderabad", "kolkata"]):
        return "Asia/Kolkata"
    elif any(k in loc for k in ["new york", "nyc", "est", "eastern", "boston", "miami"]):
        return "America/New_York"
    elif any(k in loc for k in ["los angeles", "la", "california", "pst", "pacific", "seattle"]):
        return "America/Los_Angeles"
    elif any(k in loc for k in ["chicago", "cst", "central", "dallas"]):
        return "America/Chicago"
    elif any(k in loc for k in ["london", "uk", "england", "gmt", "bst"]):
        return "Europe/London"
    elif any(k in loc for k in ["tokyo", "japan", "jst"]):
        return "Asia/Tokyo"
    elif any(k in loc for k in ["sydney", "australia"]):
        return "Australia/Sydney"
    elif any(k in loc for k in ["dubai", "uae"]):
        return "Asia/Dubai"
    elif any(k in loc for k in ["singapore"]):
        return "Asia/Singapore"
    
    return "Asia/Kolkata"


def auto_tag_media_asset(file_path: str, file_type: str = "image") -> dict:
    """
    Uses Gemini 2.5 Flash Vision to analyze an uploaded image/video asset
    and automatically extract semantic tags and visual description.
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key or not os.path.exists(file_path) or file_type == "video":
        filename = os.path.basename(file_path)
        clean_name = os.path.splitext(filename)[0].replace("_", " ").replace("-", " ")
        return {
            "ai_tags": f"uploaded, media, {clean_name}",
            "ai_description": f"Uploaded asset: {clean_name}"
        }

    try:
        from google import genai
        from google.genai import types
        import json

        client = genai.Client(api_key=api_key)
        
        with open(file_path, "rb") as f:
            image_bytes = f.read()

        mime_type = "image/jpeg"
        if file_path.lower().endswith(".png"):
            mime_type = "image/png"
        elif file_path.lower().endswith(".webp"):
            mime_type = "image/webp"

        prompt = (
            "Analyze this product/brand marketing photo. Extract:\n"
            "1. 'ai_tags': 6 to 10 relevant comma-separated keywords describing product, clothing, style, color, occasion, or scene.\n"
            "2. 'ai_description': 1-2 sentence detailed summary of what is visually shown and who it targets.\n"
            "Return ONLY valid JSON with keys 'ai_tags' and 'ai_description'."
        )

        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=[
                types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                prompt
            ]
        )

        text_out = response.text.strip()
        if text_out.startswith("```"):
            text_out = text_out.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        
        parsed = json.loads(text_out)
        raw_tags = parsed.get("ai_tags", "uploaded, product, creative")
        if isinstance(raw_tags, list):
            raw_tags = ", ".join(str(t).strip() for t in raw_tags if t)
        elif not isinstance(raw_tags, str):
            raw_tags = str(raw_tags)
        raw_desc = parsed.get("ai_description", "Uploaded brand marketing creative")
        if not isinstance(raw_desc, str):
            raw_desc = str(raw_desc)
        return {
            "ai_tags": raw_tags,
            "ai_description": raw_desc
        }
    except Exception as e:
        print(f"Auto-tagging vision error: {e}")
        filename = os.path.basename(file_path)
        clean_name = os.path.splitext(filename)[0].replace("_", " ").replace("-", " ")
        return {
            "ai_tags": f"uploaded, {clean_name}",
            "ai_description": f"Uploaded marketing media: {clean_name}"
        }


def save_permanent_asset_if_needed(image_url: Optional[str]) -> Optional[str]:
    if not image_url:
        return image_url
    if image_url.startswith("data:image/"):
        try:
            import base64
            import uuid
            header, base64_data = image_url.split(",", 1)
            ext = "png"
            if "jpeg" in header or "jpg" in header:
                ext = "jpg"
            filename = f"overlay_{uuid.uuid4().hex[:10]}.{ext}"
            file_path = os.path.join(UPLOAD_DIR, filename)
            with open(file_path, "wb") as f:
                f.write(base64.b64decode(base64_data))
            # Upload to GCS for permanent storage (survives container redeploys)
            gcs_url = upload_to_gcs(file_path, f"assets/{filename}")
            if gcs_url.startswith("http"):
                print(f"Overlay image uploaded to GCS permanently: {gcs_url}")
                return gcs_url
            # Fallback to local path if GCS not configured (local dev)
            return f"/api/assets/raw/{filename}"
        except Exception as e:
            print(f"Error saving base64 asset: {e}")
            return image_url

    if "/api/temp_assets/raw/" in image_url:
        temp_filename = image_url.split("/api/temp_assets/raw/")[-1]
        temp_path = os.path.join(TEMP_UPLOAD_DIR, temp_filename)
        if os.path.exists(temp_path):
            # Upload permanently to GCS (if on Cloud Run) or copy locally
            perm_url = upload_to_gcs(temp_path, f"assets/{temp_filename}")
            if perm_url.startswith("http"):
                return perm_url
            # Fallback: local copy
            perm_path = os.path.join(UPLOAD_DIR, temp_filename)
            import shutil
            shutil.copy(temp_path, perm_path)
            return f"/api/assets/raw/{temp_filename}"

    # Handle GCS temp-ai-gen paths — copy blob to permanent assets/ path
    BUCKET_NAME = os.environ.get("GCS_BUCKET_NAME") or "marketflow-assets-digim-496018"
    temp_ai_gen_prefix = f"https://storage.googleapis.com/{BUCKET_NAME}/temp-ai-gen/"
    if image_url.startswith(temp_ai_gen_prefix) and os.environ.get("K_SERVICE"):
        try:
            from google.cloud import storage as gcs
            client = gcs.Client()
            bucket = client.bucket(BUCKET_NAME)
            src_blob_name = "temp-ai-gen/" + image_url.split("/temp-ai-gen/")[-1]
            dest_blob_name = "assets/" + image_url.split("/temp-ai-gen/")[-1]
            src_blob = bucket.blob(src_blob_name)
            dest_blob = bucket.blob(dest_blob_name)
            if src_blob.exists():
                bucket.copy_blob(src_blob, bucket, dest_blob_name)
                print(f"Promoted temp-ai-gen image to permanent assets/: {dest_blob_name}")
                return f"https://storage.googleapis.com/{BUCKET_NAME}/{dest_blob_name}"
        except Exception as e:
            print(f"Error promoting temp-ai-gen GCS blob: {e}")

    return image_url


class BrandProfileRequest(BaseModel):
    tenant_id: int = 1
    business_name: Optional[str] = None
    business_description: Optional[str] = None
    industry: Optional[str] = None
    category: Optional[str] = None
    brand_url: Optional[str] = None
    brand_logo_url: Optional[str] = None
    brand_color_primary: Optional[str] = None
    brand_color_secondary: Optional[str] = None
    target_locations: Optional[str] = None   # comma-separated
    timezone: Optional[str] = None           # IANA timezone string e.g. Asia/Kolkata
    target_gender: Optional[str] = "All"
    target_age_min: Optional[int] = 18
    target_age_max: Optional[int] = 35
    persona_tone: Optional[str] = "casual"


@app.post("/api/onboarding/brand-profile")
def save_brand_profile(payload: BrandProfileRequest, db: Session = Depends(get_db)):
    """Save or update the brand identity profile for a tenant."""
    tenant = db.query(Tenant).filter_by(id=payload.tenant_id).first()
    if not tenant:
        # Create a stub tenant on first save (demo mode has no Google auth)
        tenant = Tenant(
            id=payload.tenant_id,
            name=payload.business_name or "Demo Business",
            email=f"demo_{payload.tenant_id}@digim.local",
            is_active=True,
        )
        db.add(tenant)

    if payload.business_name:
        tenant.name = payload.business_name
    if payload.business_description is not None:
        tenant.business_description = payload.business_description
    if payload.industry is not None:
        tenant.industry = payload.industry
    if payload.category is not None:
        tenant.category = payload.category
    if payload.brand_url is not None:
        tenant.brand_url = payload.brand_url
    if payload.brand_logo_url is not None:
        tenant.brand_logo_url = payload.brand_logo_url
    if payload.brand_color_primary is not None:
        tenant.brand_color_primary = payload.brand_color_primary
    if payload.brand_color_secondary is not None:
        tenant.brand_color_secondary = payload.brand_color_secondary
    if payload.target_locations is not None:
        tenant.target_locations = payload.target_locations
    if payload.timezone:
        tenant.timezone = payload.timezone
    elif payload.target_locations and not tenant.timezone:
        tenant.timezone = infer_timezone_from_location(payload.target_locations)
    elif not tenant.timezone:
        tenant.timezone = "Asia/Kolkata"

    if payload.target_gender is not None:
        tenant.target_gender = payload.target_gender
    if payload.target_age_min is not None:
        tenant.target_age_min = payload.target_age_min
    if payload.target_age_max is not None:
        tenant.target_age_max = payload.target_age_max
    if payload.persona_tone is not None:
        tenant.persona_tone = payload.persona_tone

    db.commit()
    db.refresh(tenant)
    return {"status": "success", "message": "Brand profile saved.", "timezone": tenant.timezone}


@app.get("/api/onboarding/brand-profile")
def get_brand_profile(tenant_id: int = 1, db: Session = Depends(get_db)):
    """Retrieve the saved brand profile for a tenant."""
    tenant = db.query(Tenant).filter_by(id=tenant_id).first()
    if not tenant:
        return {}
    tz = tenant.timezone or infer_timezone_from_location(tenant.target_locations)
    return {
        "business_name": tenant.name,
        "business_description": tenant.business_description,
        "industry": tenant.industry,
        "category": tenant.category,
        "brand_url": tenant.brand_url,
        "brand_logo_url": tenant.brand_logo_url,
        "brand_color_primary": tenant.brand_color_primary,
        "brand_color_secondary": tenant.brand_color_secondary,
        "target_locations": tenant.target_locations,
        "timezone": tz,
        "target_gender": tenant.target_gender,
        "target_age_min": tenant.target_age_min,
        "target_age_max": tenant.target_age_max,
        "persona_tone": tenant.persona_tone,
    }


class ScrapeUrlRequest(BaseModel):
    url: str


@app.post("/api/onboarding/scrape-url")
def scrape_brand_url(payload: ScrapeUrlRequest):
    """Use Gemini to extract brand name, description and industry from a public URL."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return {
            "status": "mock",
            "business_name": "Sample Brand",
            "business_description": "A creative local business.",
            "industry": "Clothing & Apparel",
        }
    try:
        import google.genai as genai
        client = genai.Client(api_key=api_key)
        prompt = (
            f"Visit this URL or use its text content to extract brand information: {payload.url}\n"
            "Return a JSON object with keys: business_name, business_description (1-2 sentences), industry.\n"
            "Respond with ONLY valid JSON, no markdown."
        )
        config = types.GenerateContentConfig(
            tools=[{"google_search": {}}]
        )
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=config,
        )
        import json
        text = response.text.strip()
        # Strip any markdown code fences
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        data = json.loads(text)
        return {"status": "success", **data}
    except Exception as e:
        return {"status": "error", "detail": str(e)}



class CampaignRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    minAge: Optional[int] = Field(18, ge=13, le=100)
    maxAge: Optional[int] = Field(65, ge=13, le=100)
    gender: Optional[str] = Field("All", min_length=1)
    freq: Optional[str] = Field("Daily", min_length=1)
    category: Optional[str] = Field("General", min_length=1)
    businessName: Optional[str] = None
    phoneNumber: Optional[str] = None
    industry: Optional[str] = None
    tone: Optional[str] = "casual"
    tenant_id: Optional[int] = 1


class CampaignPublishRequest(BaseModel):
    message: Optional[str] = None
    caption: Optional[str] = None
    image_url: Optional[str] = None
    video_url: Optional[str] = None
    cover_url: Optional[str] = None
    publish_to_instagram: bool = False
    publish_instagram: Optional[bool] = None
    publish_facebook: Optional[bool] = True
    publish_to_facebook: Optional[bool] = True
    tenant_id: int = 1
    scheduled_time: Optional[str] = None  # ISO format string or None
    campaign_id: Optional[int] = None
    format: Optional[str] = "post"  # post, story, reel
    slides: Optional[List[Dict[str, Any]]] = None

@app.get("/api/meta/status")
def get_meta_status(tenant_id: int = 1, db: Session = Depends(get_db)):
    account = db.query(MetaAccount).filter_by(tenant_id=tenant_id)\
        .order_by(MetaAccount.id.desc()).first()
    if account:
        token_valid = True
        expires_at_str = None
        expires_in_days = None
        error_msg = None

        app_id = os.environ.get("META_APP_ID", "")
        app_secret = os.environ.get("META_APP_SECRET", "")
        if account.access_token and app_id and app_secret:
            try:
                import requests
                app_access_token = f"{app_id}|{app_secret}"
                dbg_res = requests.get(
                    "https://graph.facebook.com/debug_token",
                    params={
                        "input_token": account.access_token,
                        "access_token": app_access_token
                    },
                    timeout=5
                )
                if dbg_res.status_code == 200:
                    data = dbg_res.json().get("data", {})
                    token_valid = data.get("is_valid", True)
                    exp_ts = data.get("expires_at", 0)
                    if exp_ts:
                        exp_dt = datetime.datetime.fromtimestamp(exp_ts, datetime.timezone.utc)
                        now_dt = datetime.datetime.now(datetime.timezone.utc)
                        days_diff = (exp_dt - now_dt).total_seconds() / 86400.0
                        expires_in_days = round(days_diff, 1)
                        expires_at_str = exp_dt.strftime("%d %b %Y, %I:%M %p UTC")
                    if not token_valid:
                        error_msg = data.get("error", {}).get("message", "Session has expired")
            except Exception as e:
                print(f"Error checking debug_token status in /status endpoint: {e}")

        return {
            "connected": True,
            "page_name": account.page_name,
            "page_id": account.page_id,
            "has_instagram": bool(account.ig_user_id),
            "token_valid": token_valid,
            "expires_in_days": expires_in_days,
            "expires_at": expires_at_str,
            "error_message": error_msg
        }
    return {"connected": False}

@app.post("/api/campaign/publish")
def publish_campaign(payload: CampaignPublishRequest, db: Session = Depends(get_db)):
    post_format = (payload.format or "post").lower()
    is_story = post_format in ["story", "stories"]
    is_reel = post_format in ["reel", "reels"]
    post_message = payload.message or payload.caption or ("Story" if is_story else ("Reel" if is_reel else ""))
    if not post_message and not is_story:
        raise HTTPException(status_code=400, detail="Post message cannot be empty")

    pub_ig = payload.publish_to_instagram or bool(payload.publish_instagram)
    pub_fb = payload.publish_to_facebook if payload.publish_to_facebook is not None else (payload.publish_facebook if payload.publish_facebook is not None else True)

    # Get the latest connected account that has a real page ID
    account = db.query(MetaAccount).filter_by(tenant_id=payload.tenant_id)\
        .order_by(MetaAccount.id.desc()).first()

    # Handle Scheduling
    if payload.scheduled_time:
        tenant = db.query(Tenant).filter_by(id=payload.tenant_id).first()
        tenant_tz_str = tenant.timezone if (tenant and tenant.timezone) else infer_timezone_from_location(tenant.target_locations if tenant else None)
        
        try:
            raw_time_str = payload.scheduled_time
            if raw_time_str.endswith("Z"):
                raw_dt = datetime.datetime.fromisoformat(raw_time_str.replace("Z", "+00:00"))
                utc_dt = raw_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            else:
                raw_dt = datetime.datetime.fromisoformat(raw_time_str)
                if raw_dt.tzinfo is None:
                    try:
                        from zoneinfo import ZoneInfo
                        loc_tz = ZoneInfo(tenant_tz_str)
                    except Exception:
                        from zoneinfo import ZoneInfo
                        loc_tz = ZoneInfo("Asia/Kolkata")
                    loc_dt = raw_dt.replace(tzinfo=loc_tz)
                    utc_dt = loc_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                else:
                    utc_dt = raw_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            parsed_time = utc_dt
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid scheduled_time format: {e}")
        
        # Update existing campaign if campaign_id is provided, otherwise create a new one
        campaign = None
        if payload.campaign_id:
            campaign = db.query(Campaign).filter_by(id=payload.campaign_id).first()
            
        if campaign:
            campaign.scheduled_time = parsed_time
            campaign.status = "scheduled"
            campaign.generated_text = post_message
            campaign.publish_to_facebook = pub_fb
            campaign.publish_to_instagram = pub_ig
            campaign.format = post_format
            if payload.image_url:
                # Always promote temp/base64 images to permanent GCS storage before saving
                campaign.visual_suggestion = save_permanent_asset_if_needed(payload.image_url)
        else:
            campaign = Campaign(
                tenant_id=payload.tenant_id,
                prompt="Scheduled direct post",
                category="Direct",
                min_age=18,
                max_age=65,
                gender="All",
                generated_text=post_message,
                # Always promote temp/base64 images to permanent GCS storage before saving
                visual_suggestion=save_permanent_asset_if_needed(payload.image_url),
                scheduled_time=parsed_time,
                status="scheduled",
                publish_to_facebook=pub_fb,
                publish_to_instagram=pub_ig
            )
            db.add(campaign)
        
        db.commit()
        if hasattr(db, "refresh"):
            db.refresh(campaign)

        # Log schedule action
        log = AuditLog(
            tenant_id=payload.tenant_id,
            user_email="admin@digim.com",
            action="Schedule Campaign",
            details=f"Scheduled campaign {campaign.id} for {payload.scheduled_time}"
        )
        db.add(log)
        db.commit()

        # Dispatch Cloud Task / Webhook push trigger for the exact scheduled time
        dispatch_scheduled_campaign_task(
            campaign_id=campaign.id,
            tenant_id=campaign.tenant_id,
            run_at=parsed_time
        )

        return {"status": "scheduled", "campaign_id": campaign.id, "message": f"Successfully scheduled post for {payload.scheduled_time}"}

    campaign = None
    if payload.campaign_id:
        campaign = db.query(Campaign).filter_by(id=payload.campaign_id).first()

    if not account:
        if campaign:
            campaign.status = "failed"
            campaign.failure_reason = "No Meta account connected. Please connect Facebook in Settings."
            db.commit()
        raise HTTPException(status_code=400, detail="No Meta account connected. Please connect Facebook in Settings.")

    def _record_published_campaign():
        nonlocal campaign
        now_utc = datetime.datetime.utcnow()
        media_ref = save_permanent_asset_if_needed(payload.video_url or payload.image_url)
        if campaign:
            campaign.status = "published"
            campaign.failure_reason = None
            if not campaign.scheduled_time:
                campaign.scheduled_time = now_utc
            if post_message:
                campaign.generated_text = post_message
            if media_ref:
                campaign.visual_suggestion = media_ref
            campaign.format = post_format
        else:
            campaign = Campaign(
                tenant_id=payload.tenant_id,
                prompt="Direct post",
                category="Direct",
                min_age=18,
                max_age=65,
                gender="All",
                generated_text=post_message,
                visual_suggestion=media_ref,
                scheduled_time=now_utc,
                status="published",
                publish_to_facebook=pub_fb,
                publish_to_instagram=pub_ig,
                format=post_format,
            )
            db.add(campaign)
        db.commit()
        if hasattr(db, "refresh"):
            db.refresh(campaign)

    # If the user hasn't selected a real page yet, mock the success to avoid graph API errors during testing
    if account.page_id == "pending_page_selection":
        _record_published_campaign()
        # Log mock publish
        log = AuditLog(
            tenant_id=payload.tenant_id,
            user_email="admin@digim.com",
            action="Publish Campaign (Mock)",
            details="Mock published because page_id is pending_page_selection"
        )
        db.add(log)
        db.commit()
        return {"status": "success", "message": "Mock published because page_id is pending_page_selection", "campaign_id": campaign.id if campaign else None}

    # Actual publish call to Meta
    fb_res = None
    ig_res = None
    # Convert relative/temp/base64 asset URL to permanent URL
    image_url = save_permanent_asset_if_needed(payload.image_url)
    if image_url and not image_url.startswith("http"):
        public_backend_url = os.environ.get("BACKEND_URL", "https://backend-980545668366.us-central1.run.app")
        if image_url.startswith("/"):
            image_url = f"{public_backend_url.rstrip('/')}{image_url}"

    try:
        # 1. Post to Facebook
        if pub_fb:
            pub_req = PublishRequest(
                page_id=account.page_id,
                message=post_message,
                access_token=account.access_token,
                image_url=image_url,
                video_url=payload.video_url
            )
            fb_res = publish_to_facebook(pub_req)
        
        # 2. Post to Instagram (if requested and account is linked)
        if pub_ig:
            if not account.ig_user_id:
                raise HTTPException(status_code=400, detail="No Instagram account linked to this Facebook Page")
            if not image_url and not payload.video_url:
                raise HTTPException(status_code=400, detail="Instagram publishing requires an image or video")
                
            from api.meta import publish_to_instagram, InstagramPublishRequest
            print(f"DEBUG IG PUBLISH - ig_user_id: {account.ig_user_id}")
            print(f"DEBUG IG PUBLISH - image_url: {image_url}")
            print(f"DEBUG IG PUBLISH - access_token prefix: {account.access_token[:30]}")
            if is_story and payload.video_url:
                # Video Story
                perm_vid = save_permanent_asset_if_needed(payload.video_url)
                if perm_vid and not perm_vid.startswith("http"):
                    perm_vid = f"{public_backend_url.rstrip('/')}{perm_vid}"
                print(f"DEBUG IG - Publishing Video Story: {perm_vid}")
                ig_pub_req = InstagramPublishRequest(
                    ig_user_id=account.ig_user_id,
                    video_url=perm_vid,
                    image_url=image_url,
                    caption="",
                    access_token=account.access_token,
                    media_type="STORIES"
                )
                ig_res = publish_to_instagram(ig_pub_req)
            elif is_story and payload.slides and len(payload.slides) > 1:
                # Multi-slide Story: Publish each slide sequentially to Instagram Stories
                ig_slides_res = []
                for s_idx, slide in enumerate(payload.slides):
                    s_raw_img = slide.get("image_url") or slide.get("image") or image_url
                    s_perm_img = save_permanent_asset_if_needed(s_raw_img)
                    if s_perm_img and not s_perm_img.startswith("http"):
                        s_perm_img = f"{public_backend_url.rstrip('/')}{s_perm_img}"
                    print(f"DEBUG IG - Publishing Story Slide {s_idx + 1}/{len(payload.slides)}: {s_perm_img}")
                    s_req = InstagramPublishRequest(
                        ig_user_id=account.ig_user_id,
                        image_url=s_perm_img,
                        caption="",
                        access_token=account.access_token,
                        media_type="STORIES"
                    )
                    s_res = publish_to_instagram(s_req)
                    ig_slides_res.append(s_res)
                ig_res = {"status": "success", "slides": ig_slides_res}
            elif is_reel:
                ig_pub_req = InstagramPublishRequest(
                    ig_user_id=account.ig_user_id,
                    video_url=payload.video_url or image_url,
                    image_url=image_url,
                    cover_url=payload.cover_url,
                    caption=post_message,
                    access_token=account.access_token,
                    media_type="REELS"
                )
                ig_res = publish_to_instagram(ig_pub_req)
            else:
                ig_pub_req = InstagramPublishRequest(
                    ig_user_id=account.ig_user_id,
                    image_url=image_url,
                    caption="" if is_story else post_message,
                    access_token=account.access_token,
                    media_type="STORIES" if is_story else "IMAGE"
                )
                ig_res = publish_to_instagram(ig_pub_req)
            
        _record_published_campaign()

        # Log live publish
        log = AuditLog(
            tenant_id=payload.tenant_id,
            user_email="admin@digim.com",
            action="Publish Campaign",
            details=f"Published to Facebook (and Instagram if linked)"
        )
        db.add(log)
        db.commit()

        return {
            "status": "success", 
            "fb_response": fb_res,
            "ig_response": ig_res,
            "campaign_id": campaign.id if campaign else None
        }
    except Exception as e:
        if campaign:
            campaign.status = "failed"
            err_msg = getattr(e, 'detail', str(e))
            campaign.failure_reason = str(err_msg)
            db.commit()
        raise e


import os
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

@app.post("/api/campaign/generate")
def generate_campaign(payload: CampaignRequest, db: Session = Depends(get_db)):
    api_key = os.environ.get("GEMINI_API_KEY")
    
    target_tenant_id = payload.tenant_id if payload.tenant_id is not None else 1

    existing_campaign = db.query(Campaign).filter_by(
        tenant_id=target_tenant_id,
        prompt=payload.prompt,
        category=payload.category,
        min_age=payload.minAge,
        max_age=payload.maxAge,
        gender=payload.gender,
        tone=payload.tone
    ).first()
    
    if existing_campaign:
        return {
            "status": "success",
            "id": existing_campaign.id,
            "generated_text": existing_campaign.generated_text,
            "visual_suggestion": existing_campaign.visual_suggestion,
            "is_liked": existing_campaign.is_liked,
            "cached": True
        }

    # Retrieve liked campaigns to construct few-shot learning prompt context
    liked_campaigns = db.query(Campaign).filter_by(tenant_id=target_tenant_id, is_liked=True).limit(3).all()
    few_shot_context = ""
    if liked_campaigns:
        few_shot_context = "\nBelow are examples of posts the user has saved and likes (match this style and format):\n"
        for c in liked_campaigns:
            few_shot_context += f"Input Topic: {c.prompt}\nGenerated Post: {c.generated_text}\n---\n"

    if not api_key:
        return {
            "status": "success",
            "id": 999,
            "generated_text": f"[Mock {payload.tone.capitalize()}] Experience ultimate comfort with our premium linen shirts. 🌿 Breathable, stylish, and perfect for the sun!\n\n#SummerVibes #LinenLove",
            "visual_suggestion": "A high-quality photo of a linen shirt on a sunny balcony.",
            "is_liked": False,
            "cached": False
        }
        
    try:
        client = genai.Client(api_key=api_key)
        
        # Retrieve uploaded media assets for smart matching scoped to current tenant
        target_tenant_id = payload.tenant_id if payload.tenant_id is not None else 1
        user_assets = db.query(MediaAsset).filter_by(tenant_id=target_tenant_id).all()
        asset_inventory_text = ""
        if user_assets:
            asset_inventory_text = "\nAVAILABLE UPLOADED MEDIA ASSETS IN USER'S LIBRARY:\n"
            for a in user_assets:
                tags = a.ai_tags or "none"
                desc = a.ai_description or a.filename
                asset_inventory_text += f"- ASSET_ID: {a.id} | URL: {a.url} | Tags: {tags} | Description: {desc}\n"
        else:
            asset_inventory_text = "\nAVAILABLE UPLOADED MEDIA ASSETS: None uploaded yet.\n"

        category_instruction = ""
        if payload.category == "Knowledge Info":
            category_instruction = "Style: Educational. Provide comparisons or facts."
        elif payload.category == "Promotions":
            category_instruction = "Style: High-energy. Focus on urgency."
        else:
            category_instruction = "Style: Engaging."

        brand_name = payload.businessName.strip() if payload.businessName and payload.businessName.strip() and "marketflow" not in payload.businessName.lower() else "SriKrish"
        prompt_text = f"""
        You are an expert digital marketing copywriter. {few_shot_context}
        {asset_inventory_text}
        
        Create an engaging social media post for:
        Topic: {payload.prompt}
        Audience: {payload.gender}, {payload.minAge}-{payload.maxAge}
        Category: {payload.category} ({category_instruction})
        Requested Tone: {payload.tone} (e.g., formal, casual, elaborate, shorten)
        
        CRITICAL RULES FOR POST COPY:
        1. NO PLACEHOLDERS: Do NOT include any placeholder text (such as [Your Name], [Link], [Phone], [Insert Details Here], etc.). 
           - Use the real brand name '{brand_name}' instead of brand placeholders. CRITICAL: NEVER use 'MarketFlow' or 'Marketflow'. The company name is '{brand_name}'.
           - If a phone number is provided ('{payload.phoneNumber or ""}'), use it. If not, do NOT write a phone number placeholder.
           - Do not mention links unless a specific URL is provided.
        2. TONE & STYLE: Adhere strictly to the requested tone '{payload.tone}'. If shorten, keep it extremely brief. If elaborate, write a rich post.
        3. CALL TO ACTION: Make it a clear, direct, and realistic call to action.
        4. MEDIA ASSET MATCHING: Evaluate the AVAILABLE UPLOADED MEDIA ASSETS above against this campaign topic.
           - If an uploaded asset matches the topic & audience (relevance >= 60%), select it.
           - If NO uploaded asset fits this specific campaign topic (e.g. topic is space/cars and only silk saree assets are uploaded), set MATCHED_ID to NONE and RECOMMEND_AI_GEN to TRUE.
        
        OUTPUT FORMAT:
        [CAPTION]
        Your post text here...
        
        [VISUAL_SUGGESTION]
        Brief description of an image/infographic to pair with this.

        [MATCHED_URL]
        <Asset URL string from available inventory if relevant match exists, otherwise NONE>

        [MATCH_RATIONALE]
        <1 concise sentence explaining why this uploaded asset was selected, or why no uploaded asset in the library matches this campaign theme>

        [RECOMMEND_AI_GEN]
        <TRUE if no uploaded asset matches or if user should generate custom AI image, otherwise FALSE>
        """
        
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt_text,
        )
        
        full_text = response.text
        caption = ""
        suggestion = ""
        matched_url = None
        rationale = ""
        recommend_ai_gen = False

        if "[CAPTION]" in full_text:
            parts = full_text.split("[VISUAL_SUGGESTION]")
            caption = parts[0].replace("[CAPTION]", "").strip()
            rem = parts[1] if len(parts) > 1 else ""

            if "[MATCHED_URL]" in rem:
                sugg_part, match_part = rem.split("[MATCHED_URL]", 1)
                suggestion = sugg_part.strip()
                
                m_url_val = "NONE"
                if "[MATCH_RATIONALE]" in match_part:
                    url_p, rat_p = match_part.split("[MATCH_RATIONALE]", 1)
                    m_url_val = url_p.strip()
                    if "[RECOMMEND_AI_GEN]" in rat_p:
                        rat_val, rec_val = rat_p.split("[RECOMMEND_AI_GEN]", 1)
                        rationale = rat_val.strip()
                        recommend_ai_gen = "TRUE" in rec_val.upper()
                    else:
                        rationale = rat_p.strip()
                else:
                    m_url_val = match_part.strip()
                
                if m_url_val and m_url_val != "NONE" and m_url_val.startswith("http"):
                    matched_url = m_url_val
            else:
                suggestion = rem.strip()
        else:
            caption = full_text.strip()
            suggestion = "A professional lifestyle photo related to the product."
 
        new_campaign = Campaign(
            tenant_id=target_tenant_id,
            prompt=payload.prompt,
            category=payload.category,
            min_age=payload.minAge,
            max_age=payload.maxAge,
            gender=payload.gender,
            tone=payload.tone,
            generated_text=caption,
            visual_suggestion=suggestion
        )
        db.add(new_campaign)
        db.commit()
        db.refresh(new_campaign)
        
        # Log the generation event
        log = AuditLog(
            tenant_id=target_tenant_id,
            user_email="admin@digim.com",
            action="Generate Campaign",
            details=f"Generated campaign {new_campaign.id} with tone {payload.tone}"
        )
        db.add(log)
        db.commit()

        return {
            "status": "success", 
            "id": new_campaign.id,
            "generated_text": caption,
            "visual_suggestion": suggestion,
            "matched_asset_url": matched_url,
            "match_rationale": rationale,
            "recommend_ai_gen": recommend_ai_gen,
            "is_liked": False,
            "cached": False
        }
    except Exception as e:
        import traceback
        error_msg = f"AI Error: {str(e)}\n{traceback.format_exc()}"
        print(error_msg)
        raise HTTPException(status_code=500, detail=f"Failed to generate campaign: {str(e)}")

class RefineTextRequest(BaseModel):
    text: str
    action: str = "shorten" # shorten, elaborate, formal, casual

@app.post("/api/campaign/refine-text")
def refine_campaign_text(payload: RefineTextRequest):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="Gemini API Key not configured")

    system_instruction = (
        "You are an expert social media copywriter. Refine the user's provided caption according to the requested action. "
        "Return ONLY the refined caption text with emojis and hashtags intact. Do not add intro/outro quotes or meta commentary."
    )

    if payload.action == "shorten":
        prompt = f"Make this caption punchy, concise, and significantly shorter while retaining core call to action:\n\n{payload.text}"
    elif payload.action == "elaborate":
        prompt = f"Elaborate on this caption with engaging storytelling and detail:\n\n{payload.text}"
    elif payload.action == "formal":
        prompt = f"Rewrite this caption in a professional, formal business tone:\n\n{payload.text}"
    else:
        prompt = f"Rewrite this caption in a friendly, casual conversational tone:\n\n{payload.text}"

    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.7,
            )
        )
        refined = response.text.strip()
        return {"status": "success", "refined_text": refined}
    except Exception as e:
        print(f"Refine text error: {e}")
        raise HTTPException(status_code=500, detail=str(e))
        return {
            "status": "error",
            "message": str(e)
        }

class CampaignDraftRequest(BaseModel):
    id: Optional[int] = None
    prompt: Optional[str] = ""
    category: Optional[str] = "Product Showcase"
    tone: Optional[str] = "casual"
    generated_text: Optional[str] = ""
    visual_suggestion: Optional[str] = ""
    image_url: Optional[str] = None
    scheduled_time: Optional[str] = None
    tenant_id: int = 1

@app.post("/api/campaign/draft")
def save_campaign_draft(payload: CampaignDraftRequest, db: Session = Depends(get_db)):
    campaign = None
    if payload.id:
        campaign = db.query(Campaign).filter_by(id=payload.id, tenant_id=payload.tenant_id).first()
    
    if campaign:
        campaign.prompt = payload.prompt or campaign.prompt
        campaign.category = payload.category or campaign.category
        campaign.tone = payload.tone or campaign.tone
        campaign.generated_text = payload.generated_text
        if payload.image_url:
            campaign.visual_suggestion = save_permanent_asset_if_needed(payload.image_url)
        elif payload.visual_suggestion:
            campaign.visual_suggestion = payload.visual_suggestion
        if payload.scheduled_time:
            try:
                raw_dt = datetime.datetime.fromisoformat(payload.scheduled_time.replace("Z", "+00:00"))
                campaign.scheduled_time = raw_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            except Exception:
                pass
        campaign.status = "draft"
    else:
        campaign = Campaign(
            tenant_id=payload.tenant_id,
            prompt=payload.prompt or "Draft Campaign",
            category=payload.category or "Product Showcase",
            min_age=18,
            max_age=35,
            gender="All",
            generated_text=payload.generated_text or "",
            visual_suggestion=save_permanent_asset_if_needed(payload.image_url) or payload.visual_suggestion or "",
            tone=payload.tone or "casual",
            status="draft"
        )
        db.add(campaign)
    
    db.commit()
    db.refresh(campaign)
    return {"status": "success", "id": campaign.id, "message": "Draft saved successfully"}

class LikeRequest(BaseModel):
    is_liked: bool

@app.post("/api/campaign/{campaign_id}/like")
def toggle_campaign_like(campaign_id: int, payload: LikeRequest, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(id=campaign_id).first()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    campaign.is_liked = payload.is_liked
    db.commit()
    
    # Log like action
    log = AuditLog(
        tenant_id=1,
        user_email="admin@digim.com",
        action="Like Campaign" if payload.is_liked else "Unlike Campaign",
        details=f"Campaign ID: {campaign_id}"
    )
    db.add(log)
    db.commit()

    return {"status": "success", "is_liked": campaign.is_liked}

class VoiceoverScriptRequest(BaseModel):
    text: str
    language: str = "en"  # en, kn, hi
    shop_name: Optional[str] = "Lakshmi Textiles"

@app.post("/api/campaign/voiceover-script")
def generate_voiceover_script(payload: VoiceoverScriptRequest):
    """
    Generates a natural, spoken voiceover script in English, Kannada, or Hindi
    for short video Reels.
    """
    lang = (payload.language or "en").lower()
    shop = payload.shop_name or "our store"
    raw_text = payload.text or f"Welcome to {shop}"

    # Default localized templates as guaranteed fast fallbacks
    if "kn" in lang:
        script = f"{shop}ಗೆ ಸುಸ್ವಾಗತ! ನಮ್ಮ ಹೊಸ ಸಂಗ್ರಹವನ್ನು ಅನ್ವೇಷಿಸಿ ಮತ್ತು ಆಕರ್ಷಕ ರಿಯಾಯಿತಿಗಳನ್ನು ಪಡೆಯಿರಿ. ಇಂದೇ ಭೇಟಿ ನೀಡಿ!"
    elif "hi" in lang:
        script = f"{shop} में आपका स्वागत है! हमारे नए कलेक्शन को देखें और विशेष छूट पाएं। आज ही पधारें!"
    else:
        script = f"Welcome to {shop}! Discover our latest collection and special discounts today."

    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key:
        try:
            from google import genai
            client = genai.Client(api_key=api_key)
            target_lang_name = "Kannada" if "kn" in lang else ("Hindi" if "hi" in lang else "Indian English")
            prompt = f"""
            Write a 2-sentence punchy, upbeat retail voiceover script in {target_lang_name} for a social media video Reel.
            Shop Name: {shop}
            Promotion context: {raw_text}
            
            Rules:
            1. Keep it spoken, conversational, warm, and under 25 words.
            2. In {target_lang_name} script (not Latin transliteration).
            3. No hashtags, no emojis, only spoken words.
            """
            response = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
            )
            if response and response.text:
                script = response.text.strip().replace("\"", "").replace("\n", " ")
        except Exception as e:
            print(f"Gemini voiceover script error (using localized fallback): {e}")

    return {
        "status": "success",
        "language": lang,
        "script": script
    }

def get_google_access_token() -> str:
    """Gets Google OAuth2 access token for Cloud Text-to-Speech API."""
    import google.auth
    from google.auth.transport.requests import Request
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        credentials.refresh(Request())
        return credentials.token
    except Exception:
        import subprocess
        try:
            return subprocess.check_output(["gcloud", "auth", "print-access-token"], timeout=5).decode().strip()
        except Exception:
            return ""

class VoiceoverSynthesizeRequest(BaseModel):
    text: str
    language: str = "en"  # en, kn, hi
    gender: str = "female"  # female, male
    shop_name: Optional[str] = "Lakshmi Textiles"

@app.post("/api/campaign/synthesize-voiceover")
def synthesize_voiceover(payload: VoiceoverSynthesizeRequest):
    """
    Synthesizes natural, human-like voiceover using Google Cloud Neural & WaveNet voices
    with SSML prosody, retail intonation, and breath pauses.
    """
    import re, requests
    lang = (payload.language or "en").lower()
    gender = (payload.gender or "female").lower()
    text = payload.text.strip() if payload.text else f"Welcome to {payload.shop_name or 'our store'}!"

    # Voice selection
    if "kn" in lang:
        lang_code = "kn-IN"
        voice_name = "kn-IN-Wavenet-A" if gender == "female" else "kn-IN-Wavenet-B"
    elif "hi" in lang:
        lang_code = "hi-IN"
        voice_name = "hi-IN-Neural2-A" if gender == "female" else "hi-IN-Neural2-B"
    else:
        lang_code = "en-IN"
        voice_name = "en-IN-Neural2-A" if gender == "female" else "en-IN-Neural2-B"

    # Build SSML with natural breath pauses and retail inflection
    ssml_body = re.sub(r"[!|।]\s*", " <break time=\"400ms\"/> ", text)
    ssml_body = re.sub(r"[.,]\s*", " <break time=\"300ms\"/> ", ssml_body)
    ssml = f"<speak><prosody rate=\"94%\" pitch=\"+1st\">{ssml_body}</prosody></speak>"

    token = get_google_access_token()
    if token:
        try:
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "x-goog-user-project": os.environ.get("GOOGLE_CLOUD_PROJECT", "digim-496018")
            }
            body = {
                "input": {"ssml": ssml},
                "voice": {"languageCode": lang_code, "name": voice_name},
                "audioConfig": {
                    "audioEncoding": "MP3",
                    "speakingRate": 0.94,
                    "pitch": 0.5 if gender == "female" else -0.5
                }
            }
            res = requests.post("https://texttospeech.googleapis.com/v1/text:synthesize", headers=headers, json=body, timeout=8)
            if res.status_code == 200:
                audio_base64 = res.json().get("audioContent", "")
                if audio_base64:
                    return {
                        "status": "success",
                        "audio_url": f"data:audio/mp3;base64,{audio_base64}",
                        "language": lang,
                        "voice": voice_name
                    }
        except Exception as err:
            print(f"Google Cloud TTS API error: {err}")

    return {
        "status": "fallback",
        "audio_url": None,
        "text": text,
        "language": lang_code
    }

class ImageGenRequest(BaseModel):
    prompt: str
    num_images: Optional[int] = 1
    format_type: Optional[str] = "post" # post (1:1), carousel / story (9:16 vertical)
    reference_images: Optional[List[str]] = None

@app.post("/api/campaign/generate-image")
def generate_ai_image(payload: ImageGenRequest):
    """Generate image(s) using Flux 1.1 Pro (fal.ai) with Imagen 4 fallback."""
    import uuid

    fal_key = os.environ.get("FAL_API_KEY")
    count = min(max(payload.num_images or 1, 1), 4)

    # ── Strategy 1: Flux 1.1 Pro via fal.ai ─────────────────────────────────
    if fal_key:
        try:
            import fal_client
            os.environ["FAL_KEY"] = fal_key  # fal_client reads this env var

            img_size = "portrait_16_9" if payload.format_type in ["carousel", "story"] else "square_hd"

            urls = []
            for _ in range(count):
                result = fal_client.subscribe(
                    "fal-ai/flux-pro/v1.1",
                    arguments={
                        "prompt": payload.prompt,
                        "image_size": img_size,
                        "num_images": 1,
                        "enable_safety_checker": True,
                    },
                )

                image_url = result["images"][0]["url"]
                import requests as req
                img_resp = req.get(image_url, timeout=30)
                img_resp.raise_for_status()

                filename = f"ai_gen_{uuid.uuid4().hex}.jpg"
                filepath = os.path.join(TEMP_UPLOAD_DIR, filename)
                with open(filepath, "wb") as f:
                    f.write(img_resp.content)

                public_url = upload_to_gcs(filepath, f"temp-ai-gen/{filename}")
                if not public_url.startswith("http"):
                    public_url = f"/api/temp_assets/raw/{filename}"
                urls.append(public_url)

            print(f"Flux 1.1 Pro images generated ({count}): {urls}")
            return {"status": "success", "url": urls[0], "urls": urls, "model": "flux-1.1-pro"}

        except Exception as e:
            print(f"Flux image gen error (will fallback to Imagen 4): {e}")

    # ── Strategy 2: Gemini Image Generation ─────────────────────────────────
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=400, detail="No image generation API key configured (FAL_API_KEY or GEMINI_API_KEY required)")

    try:
        client = genai.Client(api_key=api_key)
        print(f"Generating image via Gemini for: {payload.prompt}")

        # Load optional reference photos (data URL, local /api/assets/, or http(s) URL)
        ref_parts = []
        if payload.reference_images:
            import base64, requests as req_lib
            from google.genai import types as genai_types
            for ref in payload.reference_images[:4]:
                if not ref or not isinstance(ref, str):
                    continue
                try:
                    raw_bytes = None
                    mime_type = "image/jpeg"
                    if ref.startswith("data:image"):
                        header, b64_part = ref.split(",", 1)
                        if "png" in header.lower():
                            mime_type = "image/png"
                        elif "webp" in header.lower():
                            mime_type = "image/webp"
                        raw_bytes = base64.b64decode(b64_part)
                    elif ref.startswith("/api/assets/raw/") or ref.startswith("/api/temp_assets/raw/") or ref.startswith("/api/temp_assets/raw/"):
                        fname = os.path.basename(ref)
                        base_dir = TEMP_UPLOAD_DIR if ("/temp" in ref) else UPLOAD_DIR
                        fpath = os.path.join(base_dir, fname)
                        if os.path.exists(fpath):
                            if fname.lower().endswith(".png"):
                                mime_type = "image/png"
                            elif fname.lower().endswith(".webp"):
                                mime_type = "image/webp"
                            with open(fpath, "rb") as rf:
                                raw_bytes = rf.read()
                    elif ref.startswith("http://") or ref.startswith("https://"):
                        r_ref = req_lib.get(ref, timeout=15)
                        if r_ref.status_code == 200:
                            raw_bytes = r_ref.content
                            ct = r_ref.headers.get("Content-Type", "").lower()
                            if "png" in ct:
                                mime_type = "image/png"
                            elif "webp" in ct:
                                mime_type = "image/webp"
                    if raw_bytes:
                        ref_parts.append(genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime_type))
                except Exception as ref_err:
                    print(f"Skipping reference image ({ref[:40]}): {ref_err}")

        urls = []
        import re
        clean_img_prompt = re.sub(r"marketflow\s*(silks)?", "SriKrish", payload.prompt, flags=re.IGNORECASE)
        for _ in range(count):
            if ref_parts:
                prompt_text = (
                    f"Using the attached reference picture(s) as the hero product/subject, "
                    f"generate a high-quality professional marketing scene for this description: {clean_img_prompt}"
                )
                gemini_contents = [*ref_parts, prompt_text]
            else:
                prompt_text = f"Generate a high-quality professional marketing image for this description: {clean_img_prompt}"
                gemini_contents = prompt_text
            img_data = None
            
            # Try gemini-2.5-flash-image first, then fallback to gemini-3.1-flash-image
            for img_model in ["gemini-2.5-flash-image", "gemini-3.1-flash-image"]:
                try:
                    res = client.models.generate_content(
                        model=img_model,
                        contents=gemini_contents
                    )
                    if res.candidates and res.candidates[0].content and res.candidates[0].content.parts:
                        for part in res.candidates[0].content.parts:
                            if part.inline_data and part.inline_data.data:
                                img_data = part.inline_data.data
                                break
                    if img_data:
                        break
                except Exception as model_err:
                    print(f"Model {img_model} attempt error: {model_err}")

            if not img_data:
                raise Exception("No image bytes returned by Gemini image generation models")

            filename = f"ai_gen_{uuid.uuid4().hex}.png"
            filepath = os.path.join(TEMP_UPLOAD_DIR, filename)

            with open(filepath, "wb") as f:
                f.write(img_data)

            public_url = upload_to_gcs(filepath, f"temp-ai-gen/{filename}")
            if not public_url.startswith("http"):
                public_url = f"/api/temp_assets/raw/{filename}"
            urls.append(public_url)

        return {"status": "success", "url": urls[0], "urls": urls, "model": "gemini-image"}
    except Exception as e:
        print(f"Gemini image generation error: {e}")
        raise HTTPException(status_code=500, detail=str(e))




@app.post("/api/assets/upload")
async def upload_asset(file: UploadFile = File(...), tenant_id: int = 1, db: Session = Depends(get_db)):
    file_extension = os.path.splitext(file.filename)[1]
    unique_filename = f"{uuid.uuid4()}{file_extension}"
    file_path = os.path.join(UPLOAD_DIR, unique_filename)
    
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    
    # Upload to GCS
    public_url = upload_to_gcs(file_path, f"uploads/{unique_filename}")
    file_type = "video" if (file.content_type or "").startswith("video") else "image"
    
    # Perform multimodal AI vision auto-tagging
    tag_info = auto_tag_media_asset(file_path, file_type)
    ai_tags_val = tag_info.get("ai_tags")
    if isinstance(ai_tags_val, list):
        ai_tags_val = ", ".join(str(t).strip() for t in ai_tags_val if t)
    elif ai_tags_val is not None and not isinstance(ai_tags_val, str):
        ai_tags_val = str(ai_tags_val)
    ai_desc_val = tag_info.get("ai_description")
    if ai_desc_val is not None and not isinstance(ai_desc_val, str):
        ai_desc_val = str(ai_desc_val)
    
    # Save to database for persistence across redeployments
    media_entry = MediaAsset(
        tenant_id=tenant_id,
        filename=file.filename or unique_filename,
        url=public_url,
        file_type=file_type,
        ai_tags=ai_tags_val,
        ai_description=ai_desc_val
    )
    db.add(media_entry)
    db.commit()
    db.refresh(media_entry)
        
    return {
        "status": "success",
        "id": media_entry.id,
        "url": public_url,
        "filename": file.filename,
        "type": file_type,
        "ai_tags": media_entry.ai_tags,
        "ai_description": media_entry.ai_description
    }

@app.get("/api/campaigns")
def list_campaigns(tenant_id: int = 1, db: Session = Depends(get_db)):
    tenant = db.query(Tenant).filter_by(id=tenant_id).first()
    tz_str = tenant.timezone if (tenant and tenant.timezone) else infer_timezone_from_location(tenant.target_locations if tenant else None)
    
    from zoneinfo import ZoneInfo
    try:
        loc_tz = ZoneInfo(tz_str)
    except Exception:
        loc_tz = ZoneInfo("Asia/Kolkata")
        
    campaigns = db.query(Campaign).filter_by(tenant_id=tenant_id).order_by(Campaign.id.desc()).all()
    result = []
    for c in campaigns:
        img_url = None
        if c.visual_suggestion and (c.visual_suggestion.startswith('/') or c.visual_suggestion.startswith('http://') or c.visual_suggestion.startswith('https://')):
            img_url = c.visual_suggestion
            
        c_dict = {
            "id": c.id,
            "tenant_id": c.tenant_id,
            "prompt": c.prompt,
            "category": c.category,
            "min_age": c.min_age,
            "max_age": c.max_age,
            "gender": c.gender,
            "generated_text": c.generated_text,
            "visual_suggestion": c.visual_suggestion,
            "image_url": img_url,
            "tone": c.tone,
            "is_liked": c.is_liked,
            "status": c.status,
            "failure_reason": getattr(c, "failure_reason", None),
            "publish_to_instagram": getattr(c, "publish_to_instagram", False),
            "scheduled_time": None,
            "scheduled_time_local": None,
            "timezone": tz_str
        }
        if c.scheduled_time:
            utc_dt = c.scheduled_time.replace(tzinfo=datetime.timezone.utc)
            local_dt = utc_dt.astimezone(loc_tz)
            c_dict["scheduled_time"] = local_dt.isoformat()
            c_dict["scheduled_time_local"] = local_dt.strftime("%I:%M %p")
        result.append(c_dict)
    return result

class SaveToLibraryRequest(BaseModel):
    tenant_id: int = 1
    image_url: str
    file_type: Optional[str] = None

@app.post("/api/assets/save-to-library")
def save_asset_to_library(payload: SaveToLibraryRequest, db: Session = Depends(get_db)):
    """
    Saves an AI-generated image or video (temp path, data URL, or remote URL) permanently to the media library database.
    """
    if not payload.image_url:
        raise HTTPException(status_code=400, detail="Media URL is required")
        
    perm_url = save_permanent_asset_if_needed(payload.image_url)
    url_lower = (perm_url or payload.image_url).lower()
    inferred_type = payload.file_type or ("video" if (any(url_lower.endswith(ext) for ext in (".mp4", ".mov", ".webm")) or url_lower.startswith("data:video")) else "image")
    default_name = "ai_gen_video.mp4" if inferred_type == "video" else "ai_gen_asset.jpg"
    
    media_entry = MediaAsset(
        tenant_id=payload.tenant_id,
        filename=os.path.basename(perm_url) if perm_url and not perm_url.startswith("data:") else default_name,
        url=perm_url,
        file_type=inferred_type,
        ai_tags=f"ai_generated, saved, {inferred_type}",
        ai_description=f"Saved AI-generated marketing {inferred_type}"
    )
    db.add(media_entry)
    db.commit()
    db.refresh(media_entry)
    
    return {"status": "success", "url": perm_url, "file_type": inferred_type, "message": f"{inferred_type.capitalize()} added to media library!"}

class AvatarReelRequest(BaseModel):
    tenant_id: int = 1
    avatar_gender: str = "female"  # "female" | "male"
    avatar_image_url: Optional[str] = None
    business_name: str = "Lakshmi Textiles"
    business_type: str = "festive silk sarees and ethnic wear"
    script: str = ""
    language: str = "en"  # "en" | "kn" | "hi"

@app.post("/api/campaign/generate-avatar-reel")
def generate_avatar_reel(payload: AvatarReelRequest, db: Session = Depends(get_db)):
    """
    Generates a Talking Avatar Reel with a Male or Female presenter tailored to the business.
    1. Generates (or reuses) a 9:16 vertical studio presenter portrait via Gemini.
    2. Synthesizes studio Neural2/WaveNet voiceover in en/kn/hi matching the presenter gender.
    3. If FAL_API_KEY is configured, runs lip-sync (fal-ai/sadtalker) to output a real talking .mp4 video.
       Otherwise returns the presenter portrait + synced voiceover for live preview.
    """
    gender = "male" if (payload.avatar_gender or "").lower() == "male" else "female"
    lang = (payload.language or "en").lower()
    script_text = (payload.script or "").strip() or f"Namaste! Welcome to {payload.business_name}. Explore our exclusive {payload.business_type} collection today!"

    # Step 1: Reuse fixed per-account Male/Female avatar if already created, else generate & save once
    avatar_tag = f"brand_avatar_{gender}"
    avatar_url = payload.avatar_image_url
    if not avatar_url:
        existing_avatar = (
            db.query(MediaAsset)
            .filter(MediaAsset.tenant_id == payload.tenant_id, MediaAsset.ai_tags == avatar_tag)
            .order_by(MediaAsset.id.asc())
            .first()
        )
        if existing_avatar and existing_avatar.url:
            avatar_url = existing_avatar.url
        else:
            person_desc = (
                "friendly, charismatic Indian female boutique presenter in her late 20s wearing elegant festive ethnic attire, warm welcoming smile, looking directly into the camera"
                if gender == "female"
                else "friendly, charismatic Indian male brand presenter in his early 30s wearing smart ethnic-modern attire, warm confident smile, looking directly into the camera"
            )
            avatar_prompt = (
                f"Vertical 9:16 medium close-up studio portrait of a {person_desc}, "
                f"standing inside a softly blurred upscale {payload.business_name} ({payload.business_type}) store background, "
                f"soft golden commercial key lighting, crisp 4k DSLR video frame look, centered head and shoulders for talking-head video."
            )
            img_res = generate_ai_image(ImageGenRequest(prompt=avatar_prompt, num_images=1, format_type="story"))
            urls = img_res.get("urls") or ([img_res.get("url")] if img_res.get("url") else [])
            if not urls:
                raise HTTPException(status_code=500, detail="Failed to generate presenter avatar portrait")
            perm_avatar_url = save_permanent_asset_if_needed(urls[0]) or urls[0]
            avatar_url = perm_avatar_url
            db.add(MediaAsset(
                tenant_id=payload.tenant_id,
                filename=f"brand_avatar_{gender}_{payload.tenant_id}.jpg",
                url=avatar_url,
                file_type="image",
                ai_tags=avatar_tag,
                ai_description=f"Fixed {gender} brand presenter avatar for {payload.business_name}"
            ))
            db.commit()

    # Step 2: Synthesize studio voiceover matching gender and language
    vo_res = synthesize_voiceover(VoiceoverSynthesizeRequest(
        text=script_text,
        language=lang,
        gender=gender,
        shop_name=payload.business_name
    ))
    audio_url = vo_res.get("audio_url", "")

    # Step 3A: Lip-sync to real MP4 via Modal.com Serverless GPU (Preferred - ~$0.003/video, $30/mo free tier)
    modal_url = (os.environ.get("MODAL_LIPSYNC_URL") or "").strip()
    if modal_url and audio_url:
        try:
            import base64, uuid, requests as req_lib
            # Read presenter image bytes
            img_bytes = None
            if avatar_url.startswith("/api/temp_assets/raw/") or avatar_url.startswith("/api/assets/raw/"):
                fname = os.path.basename(avatar_url)
                local_img = os.path.join(TEMP_UPLOAD_DIR if "/temp" in avatar_url else UPLOAD_DIR, fname)
                if os.path.exists(local_img):
                    with open(local_img, "rb") as f_img:
                        img_bytes = f_img.read()
            elif avatar_url.startswith("http://") or avatar_url.startswith("https://"):
                r_img = req_lib.get(avatar_url, timeout=20)
                if r_img.status_code == 200:
                    img_bytes = r_img.content
            elif avatar_url.startswith("data:image"):
                img_bytes = base64.b64decode(avatar_url.split(",", 1)[1])

            audio_b64 = audio_url.split(",", 1)[1] if audio_url.startswith("data:audio") else ""
            if img_bytes and audio_b64:
                m_res = req_lib.post(
                    modal_url,
                    json={
                        "image_base64": base64.b64encode(img_bytes).decode("utf-8"),
                        "audio_base64": audio_b64,
                    },
                    timeout=180,
                )
                if m_res.status_code == 200:
                    m_data = m_res.json()
                    if m_data.get("status") == "success" and m_data.get("video_base64"):
                        vid_fname = f"avatar_reel_{uuid.uuid4().hex[:8]}.mp4"
                        vid_path = os.path.join(TEMP_UPLOAD_DIR, vid_fname)
                        with open(vid_path, "wb") as vf:
                            vf.write(base64.b64decode(m_data["video_base64"]))
                        return {
                            "status": "success",
                            "mode": "lip_sync_mp4",
                            "video_url": f"/api/temp_assets/raw/{vid_fname}",
                            "avatar_url": avatar_url,
                            "audio_url": audio_url,
                            "gender": gender,
                        }
        except Exception as e:
            print(f"Modal.com lip-sync error (falling back): {e}")

    # Step 3B: Lip-sync to real MP4 via fal.ai SadTalker if FAL_API_KEY is configured
    fal_key = (os.environ.get("FAL_API_KEY") or "").strip()
    if fal_key and "SUPERADMIN_PASSWORD" not in fal_key and audio_url:
        try:
            import fal_client, base64, tempfile, uuid
            os.environ["FAL_KEY"] = fal_key

            # Upload portrait and audio to fal storage if they are local paths or data URLs
            source_img_url = avatar_url
            if avatar_url.startswith("/api/temp_assets/raw/") or avatar_url.startswith("/api/assets/raw/"):
                fname = os.path.basename(avatar_url)
                local_img = os.path.join(TEMP_UPLOAD_DIR if "/temp" in avatar_url else UPLOAD_DIR, fname)
                if os.path.exists(local_img):
                    source_img_url = fal_client.upload_file(local_img)

            driven_audio_url = audio_url
            if audio_url.startswith("data:audio"):
                b64_data = audio_url.split(",", 1)[1]
                tmp_mp3 = os.path.join(TEMP_UPLOAD_DIR, f"vo_{uuid.uuid4().hex[:8]}.mp3")
                with open(tmp_mp3, "wb") as f_mp3:
                    f_mp3.write(base64.b64decode(b64_data))
                driven_audio_url = fal_client.upload_file(tmp_mp3)

            result = fal_client.subscribe(
                "fal-ai/sadtalker",
                arguments={
                    "source_image_url": source_img_url,
                    "driven_audio_url": driven_audio_url,
                    "still": False,
                    "preprocess": "full"
                }
            )
            remote_video_url = (result.get("video") or {}).get("url")
            if remote_video_url:
                # Download locally so it can be previewed, saved to library, and downloaded
                import requests as req_lib
                v_resp = req_lib.get(remote_video_url, timeout=60)
                if v_resp.status_code == 200:
                    vid_fname = f"avatar_reel_{uuid.uuid4().hex[:8]}.mp4"
                    vid_path = os.path.join(TEMP_UPLOAD_DIR, vid_fname)
                    with open(vid_path, "wb") as vf:
                        vf.write(v_resp.content)
                    return {
                        "status": "success",
                        "mode": "lip_sync_mp4",
                        "video_url": f"/api/temp_assets/raw/{vid_fname}",
                        "avatar_url": avatar_url,
                        "audio_url": audio_url,
                        "gender": gender
                    }
        except Exception as e:
            print(f"fal.ai SadTalker error (falling back to avatar preview): {e}")

    return {
        "status": "success",
        "mode": "avatar_preview",
        "avatar_url": avatar_url,
        "audio_url": audio_url,
        "gender": gender,
        "needs_fal_key": not (bool(fal_key) and "SUPERADMIN_PASSWORD" not in fal_key)
    }

class I2VReelRequest(BaseModel):
    prompt: str
    reference_images: Optional[List[str]] = None
    motion_bucket_id: Optional[int] = 127
    fps: Optional[int] = 7

@app.post("/api/campaign/generate-i2v-reel")
def generate_i2v_reel(payload: I2VReelRequest):
    """
    Generates a real moving .mp4 Image-to-Video Reel:
    1. Creates a 9:16 vertical hero visual via Gemini (incorporating reference_images if provided).
    2. Animates it via Modal.com Stable Video Diffusion XT (MODAL_I2V_URL) into a real .mp4 clip.
    """
    import base64, uuid, requests as req_lib

    img_res = generate_ai_image(ImageGenRequest(
        prompt=payload.prompt,
        num_images=1,
        format_type="story",
        reference_images=payload.reference_images
    ))
    urls = img_res.get("urls") or ([img_res.get("url")] if img_res.get("url") else [])
    if not urls:
        raise HTTPException(status_code=500, detail="Failed to generate base scene image")

    hero_url = urls[0]
    modal_i2v_url = (os.environ.get("MODAL_I2V_URL") or "").strip()
    if modal_i2v_url:
        try:
            img_bytes = None
            if hero_url.startswith("/api/temp_assets/raw/") or hero_url.startswith("/api/temp_assets/raw/") or hero_url.startswith("/api/assets/raw/"):
                fname = os.path.basename(hero_url)
                for candidate_dir in (TEMP_UPLOAD_DIR, TEMP_UPLOAD_DIR, UPLOAD_DIR, UPLOAD_DIR):
                    fpath = os.path.join(candidate_dir, fname)
                    if os.path.exists(fpath):
                        with open(fpath, "rb") as f_img:
                            img_bytes = f_img.read()
                        break
            elif hero_url.startswith("http://") or hero_url.startswith("https://"):
                r_img = req_lib.get(hero_url, timeout=20)
                if r_img.status_code == 200:
                    img_bytes = r_img.content
            elif hero_url.startswith("data:image"):
                img_bytes = base64.b64decode(hero_url.split(",", 1)[1])

            if img_bytes:
                m_res = req_lib.post(
                    modal_i2v_url,
                    json={
                        "image_base64": base64.b64encode(img_bytes).decode("utf-8"),
                        "motion_bucket_id": payload.motion_bucket_id or 127,
                        "fps": payload.fps or 7,
                    },
                    timeout=240,
                )
                if m_res.status_code == 200:
                    m_data = m_res.json()
                    if m_data.get("status") == "success" and m_data.get("video_base64"):
                        vid_fname = f"i2v_reel_{uuid.uuid4().hex[:8]}.mp4"
                        vid_path = os.path.join(TEMP_UPLOAD_DIR, vid_fname)
                        with open(vid_path, "wb") as vf:
                            vf.write(base64.b64decode(m_data["video_base64"]))
                        return {
                            "status": "success",
                            "mode": "i2v_mp4",
                            "video_url": f"/api/temp_assets/raw/{vid_fname}",
                            "cover_url": hero_url,
                            "urls": urls,
                        }
        except Exception as e:
            print(f"Modal I2V error (falling back to scene image): {e}")

    return {
        "status": "success",
        "mode": "scenes",
        "cover_url": hero_url,
        "urls": urls,
    }

class StoryboardReelRequest(BaseModel):
    prompt: str
    business_name: Optional[str] = "Lakshmi Textiles"
    num_scenes: Optional[int] = 3
    language: Optional[str] = "en"
    gender: Optional[str] = "female"
    include_voiceover: Optional[bool] = True

@app.post("/api/campaign/generate-storyboard-reel")
def generate_storyboard_reel(payload: StoryboardReelRequest):
    """
    1-Click Auto-Director + Wan 2.1 Multi-Scene Video Reel:
    1. Uses Gemini 2.5 Flash to split a 1-line idea or full script into 2-4 consistent
       single-action visual prompts + a matching voiceover narration.
    2. Synthesizes studio voiceover MP3 (if include_voiceover=True).
    3. Sends scenes + audio to Modal.com Wan 2.1 (MODAL_WAN_URL) to render realistic
       human-acting clips stitched into one 9:16 .mp4 Reel.
    """
    import base64, json, uuid, requests as req_lib

    num_scenes = min(max(payload.num_scenes or 3, 2), 4)
    scenes = []
    vo_script = ""

    api_key = os.environ.get("GEMINI_API_KEY")
    if api_key:
        try:
            client = genai.Client(api_key=api_key)
            director_prompt = f"""You are a commercial film director for an Indian retail brand '{payload.business_name}'.
Break the following idea/script into EXACTLY {num_scenes} sequential, realistic 4-second video scene prompts for a 9:16 vertical Instagram Reel, plus a short 2-sentence voiceover script.
Rules for each scene prompt:
- Describe ONE clear physical human action or camera movement (e.g. walking in, adjusting jacket, smiling at counter).
- Repeat the main person's appearance & outfit in every scene so characters stay consistent.
- Photorealistic 4k commercial cinematography, warm store lighting, natural Indian expressions.
- Return ONLY valid JSON with keys: "scenes" (array of {num_scenes} strings) and "voiceover" (string).

User Request:
{payload.prompt}"""
            res = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=director_prompt
            )
            txt = (res.text or "").strip()
            if txt.startswith("```"):
                txt = txt.split(chr(10), 1)[-1].rsplit("```", 1)[0].strip()
            parsed = json.loads(txt)
            if isinstance(parsed.get("scenes"), list):
                scenes = [str(s).strip() for s in parsed["scenes"] if str(s).strip()][:num_scenes]
            vo_script = str(parsed.get("voiceover") or "").strip()
        except Exception as dir_err:
            print(f"Auto-director parse fallback: {dir_err}")

    if not scenes:
        scenes = [f"Vertical 9:16 commercial shot for {payload.business_name}: {payload.prompt[:250]}"]

    audio_b64 = ""
    if payload.include_voiceover and vo_script:
        try:
            vo_res = synthesize_voiceover(VoiceoverSynthesizeRequest(
                text=vo_script,
                language=payload.language or "en",
                gender=payload.gender or "female",
                shop_name=payload.business_name or "Lakshmi Textiles",
            ))
            audio_url = vo_res.get("audio_url") or ""
            if audio_url.startswith("data:audio"):
                audio_b64 = audio_url.split(",", 1)[1]
        except Exception as vo_err:
            print(f"Storyboard voiceover fallback: {vo_err}")

    modal_wan_url = (os.environ.get("MODAL_WAN_URL") or "").strip()
    if modal_wan_url:
        try:
            m_res = req_lib.post(
                modal_wan_url,
                json={
                    "scenes": scenes,
                    "audio_base64": audio_b64,
                    "num_frames": 49,
                    "fps": 16,
                },
                timeout=480,
            )
            if m_res.status_code == 200:
                m_data = m_res.json()
                if m_data.get("status") == "success" and m_data.get("video_base64"):
                    vid_fname = f"wan_reel_{uuid.uuid4().hex[:8]}.mp4"
                    vid_path = os.path.join(TEMP_UPLOAD_DIR, vid_fname)
                    with open(vid_path, "wb") as vf:
                        vf.write(base64.b64decode(m_data["video_base64"]))
                    return {
                        "status": "success",
                        "mode": "wan_mp4",
                        "video_url": f"/api/temp_assets/raw/{vid_fname}",
                        "scenes": scenes,
                        "voiceover_script": vo_script,
                    }
        except Exception as wan_err:
            print(f"Modal Wan 2.1 error: {wan_err}")

    raise HTTPException(status_code=503, detail="Wan 2.1 video worker unavailable or timed out. Please try again.")

@app.get("/api/assets")
def list_assets(tenant_id: int = 1, db: Session = Depends(get_db)):
    assets = []
    
    # Fetch from Database for this specific tenant ONLY
    db_assets = db.query(MediaAsset).filter_by(tenant_id=tenant_id).order_by(MediaAsset.id.desc()).all()
    for item in db_assets:
        assets.append({
            "id": str(item.id),
            "url": item.url,
            "name": item.filename,
            "type": item.file_type,
            "ai_tags": item.ai_tags or "",
            "ai_description": item.ai_description or ""
        })
    return assets

class AssetTagUpdateRequest(BaseModel):
    ai_tags: Optional[str] = None
    ai_description: Optional[str] = None

@app.put("/api/assets/{asset_id}/tags")
def update_asset_tags(asset_id: str, payload: AssetTagUpdateRequest, tenant_id: int = 1, db: Session = Depends(get_db)):
    asset = None
    if asset_id.isdigit():
        asset = db.query(MediaAsset).filter_by(id=int(asset_id), tenant_id=tenant_id).first()
    if not asset:
        asset = db.query(MediaAsset).filter_by(tenant_id=tenant_id).filter(
            (MediaAsset.filename == asset_id) | (MediaAsset.url.contains(asset_id))
        ).first()
    
    if not asset:
        raise HTTPException(status_code=404, detail="Asset not found")
        
    if payload.ai_tags is not None:
        asset.ai_tags = payload.ai_tags
    if payload.ai_description is not None:
        asset.ai_description = payload.ai_description
        
    db.commit()
    db.refresh(asset)
    return {"status": "success", "id": asset.id, "ai_tags": asset.ai_tags, "ai_description": asset.ai_description}

from fastapi.responses import FileResponse

@app.delete("/api/assets/{filename}")
def delete_asset(filename: str, tenant_id: int = 1, db: Session = Depends(get_db)):
    # Support deleting by numeric MediaAsset.id OR by filename/URL substring
    if filename.isdigit():
        matches = db.query(MediaAsset).filter_by(tenant_id=tenant_id).filter(
            (MediaAsset.id == int(filename)) | (MediaAsset.filename == filename)
        ).all()
    else:
        matches = db.query(MediaAsset).filter_by(tenant_id=tenant_id).filter(
            (MediaAsset.filename == filename) | (MediaAsset.url.contains(filename))
        ).all()

    deleted_names = [m.filename for m in matches if m.filename]
    for m in matches:
        db.delete(m)
    db.commit()

    # Remove from local filesystem if no other tenant references it
    for fname in (deleted_names or [filename]):
        other_refs = db.query(MediaAsset).filter_by(filename=fname).first()
        if not other_refs:
            file_path = os.path.join(UPLOAD_DIR, fname)
            if os.path.exists(file_path):
                os.remove(file_path)
    return {"status": "success", "deleted": len(matches), "message": f"Deleted {filename}"}

@app.delete("/api/campaigns/{campaign_id}")
def delete_campaign(campaign_id: int, tenant_id: int = 1, db: Session = Depends(get_db)):
    campaign = db.query(Campaign).filter_by(id=campaign_id, tenant_id=tenant_id).first()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign post not found")
    
    db.delete(campaign)
    db.commit()

    # Log the deletion
    log = AuditLog(
        tenant_id=tenant_id,
        user_email="admin@digim.com",
        action="Delete Campaign",
        details=f"Deleted scheduled/draft campaign {campaign_id}"
    )
    db.add(log)
    db.commit()

    return {"status": "success", "message": f"Successfully deleted campaign {campaign_id}"}

@app.get("/api/assets/raw/{filename}")
def get_asset_file(filename: str):
    # Try assets directory first
    file_path = os.path.join(UPLOAD_DIR, filename)
    if os.path.exists(file_path):
        return FileResponse(file_path)
        
    # Fallback to uploads directory
    uploads_dir = os.path.join(os.path.dirname(__file__), "uploads")
    fallback_path = os.path.join(uploads_dir, filename)
    if os.path.exists(fallback_path):
        return FileResponse(fallback_path)
        
    raise HTTPException(status_code=404, detail="File not found")

@app.get("/api/admin/logs")
def get_audit_logs(user_email: str = "admin@digim.com", db: Session = Depends(get_db)):
    if "admin" not in user_email:
        raise HTTPException(status_code=403, detail="Forbidden: Admin access required")
    logs = db.query(AuditLog).order_by(AuditLog.timestamp.desc()).limit(100).all()
    return logs

class UserRoleRequest(BaseModel):
    email: str
    role: str

@app.post("/api/admin/users/role")
def assign_user_role(payload: UserRoleRequest, admin_email: str = "admin@digim.com", db: Session = Depends(get_db)):
    if "admin" not in admin_email:
        raise HTTPException(status_code=403, detail="Forbidden: Admin access required")
    user = db.query(User).filter_by(email=payload.email).first()
    if not user:
        user = User(email=payload.email, tenant_id=1, role=payload.role)
        db.add(user)
    else:
        user.role = payload.role
    db.commit()
    return {"status": "success", "email": payload.email, "role": payload.role}

@app.get("/")
def health_check():
    return {"status": "ok", "message": "SriKrish AI Backend is running"}

import threading
import time

class TaskWebhookPayload(BaseModel):
    campaign_id: int
    tenant_id: Optional[int] = None
    secret: Optional[str] = None

def execute_scheduled_campaign(campaign_id: int, db: Session):
    """
    Executes publication of a single scheduled campaign.
    Shared by Cloud Tasks webhook trigger and fallback scheduler.
    """
    post = db.query(Campaign).filter_by(id=campaign_id).first()
    if not post:
        raise HTTPException(status_code=404, detail=f"Campaign {campaign_id} not found")

    if post.status != "scheduled":
        return {"status": "skipped", "message": f"Campaign is not scheduled (current status: {post.status})"}

    print(f"Publishing scheduled campaign ID: {post.id} (tenant {post.tenant_id})...")
    account = db.query(MetaAccount).filter_by(tenant_id=post.tenant_id)\
        .order_by(MetaAccount.id.desc()).first()
    if not account:
        post.status = "failed"
        post.failure_reason = "No Meta account connected for tenant."
        db.commit()
        raise HTTPException(status_code=400, detail="No Meta account connected for tenant")

    if account.page_id == "pending_page_selection":
        post.status = "published"
        db.commit()
        return {"status": "success", "message": "Mock published for pending page selection"}

    try:
        image_url = save_permanent_asset_if_needed(post.visual_suggestion)
        if image_url and not image_url.startswith("http"):
            public_backend_url = os.environ.get("BACKEND_URL", "https://backend-uaicdvk4ka-uc.a.run.app")
            if image_url.startswith("/"):
                image_url = f"{public_backend_url.rstrip('/')}{image_url}"
            else:
                image_url = "https://picsum.photos/id/237/600/600.jpg"

        fb_res = None
        ig_res = None

        # 1. Publish to Facebook
        if getattr(post, "publish_to_facebook", True):
            pub_req = PublishRequest(
                page_id=account.page_id,
                message=post.generated_text,
                access_token=account.access_token,
                image_url=image_url
            )
            fb_res = publish_to_facebook(pub_req)

        # 2. Publish to Instagram
        if getattr(post, "publish_to_instagram", False):
            if account.ig_user_id and image_url:
                from api.meta import publish_to_instagram, InstagramPublishRequest
                is_story_sched = (getattr(post, "format", "post") or "post").lower() in ["story", "stories"]
                is_reel_sched = (getattr(post, "format", "post") or "post").lower() in ["reel", "reels"]
                ig_pub_req = InstagramPublishRequest(
                    ig_user_id=account.ig_user_id,
                    image_url=image_url,
                    video_url=image_url if is_reel_sched else None,
                    caption="" if is_story_sched else post.generated_text,
                    access_token=account.access_token,
                    media_type="REELS" if is_reel_sched else ("STORIES" if is_story_sched else "IMAGE")
                )
                ig_res = publish_to_instagram(ig_pub_req)
            else:
                print(f"Skipping Instagram auto-publish for campaign {post.id} (no IG account or no image)")

        post.status = "published"
        post.failure_reason = None

        # Log the auto-publish action
        log = AuditLog(
            tenant_id=post.tenant_id,
            user_email="system@digim.com",
            action="Auto-Publish Scheduled Post",
            details=f"Campaign ID: {post.id} successfully published to FB/IG via push webhook."
        )
        db.add(log)
    except Exception as pub_err:
        print(f"Error publishing scheduled post {post.id}: {pub_err}")
        post.status = "failed"
        err_str = str(pub_err)
        if "session has expired" in err_str.lower() or "error validating access token" in err_str.lower() or "invalid oauth" in err_str.lower():
            post.failure_reason = "Facebook session expired. Please reconnect Facebook in Settings → Integrations."
        else:
            post.failure_reason = err_str[:300]
        db.commit()
        raise HTTPException(status_code=500, detail=f"Failed to publish post: {err_str}")

    db.commit()

    # Backup updated database to GCS
    try:
        from db.database import sync_db_to_gcs
        sync_db_to_gcs()
    except Exception as gcs_err:
        print(f"Failed to backup database to GCS: {gcs_err}")

    return {"status": "success", "campaign_id": post.id, "fb_response": fb_res, "ig_response": ig_res}


@app.post("/api/tasks/publish-scheduled")
def publish_scheduled_task_webhook(payload: TaskWebhookPayload, db: Session = Depends(get_db)):
    """
    Push Webhook endpoint triggered by Google Cloud Tasks (or local push scheduler).
    """
    expected_secret = os.environ.get("TASK_WEBHOOK_SECRET")
    if expected_secret and payload.secret != expected_secret:
        raise HTTPException(status_code=403, detail="Unauthorized task webhook call")
    return execute_scheduled_campaign(campaign_id=payload.campaign_id, db=db)


def process_scheduled_campaigns():
    """
    Fallback polling loop. Only runs if ENABLE_POLL_SCHEDULER=true.
    """
    while True:
        time.sleep(30)
        from db.database import SessionLocal
        db = SessionLocal()
        try:
            now = datetime.datetime.utcnow()
            sched_posts = db.query(Campaign).filter(
                Campaign.status == "scheduled",
                Campaign.scheduled_time <= now
            ).all()

            for post in sched_posts:
                try:
                    execute_scheduled_campaign(post.id, db)
                except Exception as e:
                    print(f"Scheduler processing failed for campaign {post.id}: {e}")
        except Exception as err:
            print(f"Error in scheduler processor loop: {err}")
        finally:
            db.close()

from db.schema import ArchivedCampaign
from utils.storage import get_gcs_bucket_size_bytes

# NOTE: Archival and pruning worker intentionally removed.
# At this stage of the product there are too few users and campaigns to warrant
# automatic deletion. Re-enable when DB size becomes a real concern (>10k rows).

@app.get("/api/storage/status")
def get_storage_status():
    size_bytes = get_gcs_bucket_size_bytes()
    limit_bytes = 5 * 1024 * 1024 * 1024  # 5GB Always Free limit
    used_gb = round(size_bytes / (1024 ** 3), 2)
    percentage = round((size_bytes / limit_bytes) * 100, 1) if limit_bytes > 0 else 0
    return {
        "used_bytes": size_bytes,
        "used_gb": used_gb,
        "limit_gb": 5.0,
        "percentage": percentage,
        "warning_threshold_exceeded": percentage > 90.0
    }

@app.get("/api/campaigns/archived")
def list_archived_campaigns(tenant_id: int = 1, db: Session = Depends(get_db)):
    archived = db.query(ArchivedCampaign).filter_by(tenant_id=tenant_id).order_by(ArchivedCampaign.archived_at.desc()).all()
    return archived

@app.get("/api/campaigns/archival-warnings")
def get_archival_warnings(tenant_id: int = 1, db: Session = Depends(get_db)):
    now = datetime.datetime.utcnow()
    eighty_three_days_ago = now - datetime.timedelta(days=83)
    ninety_days_ago = now - datetime.timedelta(days=90)
    
    # Posts published between 83 and 90 days ago (will archive in next 7 days)
    warning_posts = db.query(Campaign).filter(
        Campaign.tenant_id == tenant_id,
        Campaign.status == "published",
        Campaign.scheduled_time <= eighty_three_days_ago,
        Campaign.scheduled_time > ninety_days_ago
    ).all()
    
    result = []
    for p in warning_posts:
        days_until = 90 - (now - p.scheduled_time).days
        result.append({
            "id": p.id,
            "prompt": p.prompt,
            "generated_text": p.generated_text,
            "scheduled_time": p.scheduled_time,
            "days_until_archival": max(1, days_until)
        })
    return result

@app.post("/api/campaigns/archived/{archived_id}/unarchive")
def unarchive_campaign(archived_id: int, tenant_id: int = 1, db: Session = Depends(get_db)):
    archived = db.query(ArchivedCampaign).filter_by(id=archived_id, tenant_id=tenant_id).first()
    if not archived:
        raise HTTPException(status_code=404, detail="Archived campaign not found")

    restored = Campaign(
        tenant_id=archived.tenant_id,
        prompt=archived.prompt,
        category=archived.category,
        min_age=archived.min_age,
        max_age=archived.max_age,
        gender=archived.gender,
        generated_text=archived.generated_text,
        visual_suggestion=archived.visual_suggestion,
        tone=archived.tone,
        is_liked=archived.is_liked,
        scheduled_time=archived.scheduled_time,
        status="published"
    )
    db.add(restored)
    db.delete(archived)
    db.commit()
    return {"status": "success", "message": "Restored archived post to active history"}

@app.post("/api/campaigns/{campaign_id}/archive")
def archive_campaign(campaign_id: int, tenant_id: int = 1, db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter_by(id=campaign_id, tenant_id=tenant_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    archived = ArchivedCampaign(
        tenant_id=camp.tenant_id,
        prompt=camp.prompt,
        category=camp.category,
        min_age=camp.min_age,
        max_age=camp.max_age,
        gender=camp.gender,
        generated_text=camp.generated_text,
        visual_suggestion=camp.visual_suggestion,
        tone=camp.tone,
        is_liked=camp.is_liked,
        scheduled_time=camp.scheduled_time,
        status="archived",
        archived_at=datetime.datetime.utcnow()
    )
    db.add(archived)
    db.delete(camp)
    db.commit()
    return {"status": "success", "message": "Moved campaign to archive"}

@app.post("/api/campaigns/{campaign_id}/keep-active")
def keep_campaign_active(campaign_id: int, tenant_id: int = 1, db: Session = Depends(get_db)):
    camp = db.query(Campaign).filter_by(id=campaign_id, tenant_id=tenant_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    camp.scheduled_time = datetime.datetime.utcnow()
    db.commit()
    return {"status": "success", "message": "Retention period refreshed for 90 days"}

@app.on_event("startup")
def start_scheduler():
    if os.environ.get("ENABLE_POLL_SCHEDULER", "false").lower() == "true":
        print("Starting legacy 30-second polling scheduler worker...")
        threading.Thread(target=process_scheduled_campaigns, daemon=True).start()
    else:
        print("Push/Webhook scheduler active (Google Cloud Tasks). 30-second polling thread is disabled.")

