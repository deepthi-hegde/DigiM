from fastapi.testclient import TestClient
from main import app

client = TestClient(app)

def test_health_check():
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "message": "SriKrish AI Backend is running"}

def test_campaign_generate_success():
    payload = {
        "prompt": "Test campaign",
        "minAge": 18,
        "maxAge": 45,
        "gender": "Female",
        "freq": "Everyday",
        "category": "Promotions"
    }
    response = client.post("/api/campaign/generate", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"

def test_campaign_generate_missing_field():
    payload = {
        "minAge": 18,
        "maxAge": 45,
        "gender": "Female",
        "freq": "Everyday",
        "category": "Promotions"
        # missing prompt
    }
    response = client.post("/api/campaign/generate", json=payload)
    assert response.status_code == 422 # Unprocessable Entity

def test_campaign_generate_invalid_type():
    payload = {
        "prompt": "Test campaign",
        "minAge": "eighteen",
        "maxAge": "forty-five", # Should be int
        "gender": "Female",
        "freq": "Everyday",
        "category": "Promotions"
    }
    response = client.post("/api/campaign/generate", json=payload)
    assert response.status_code == 422

def test_campaign_generate_out_of_bounds_age_too_low():
    payload = {
        "prompt": "Test campaign",
        "minAge": 10, # Below 13
        "maxAge": 45,
        "gender": "Female",
        "freq": "Everyday",
        "category": "Promotions"
    }
    response = client.post("/api/campaign/generate", json=payload)
    assert response.status_code == 422
    assert "greater than or equal to 13" in response.text or "Input should be greater than or equal to 13" in response.text

def test_campaign_generate_out_of_bounds_age_too_high():
    payload = {
        "prompt": "Test campaign",
        "minAge": 18,
        "maxAge": 150, # Above 100
        "gender": "Female",
        "freq": "Everyday",
        "category": "Promotions"
    }
    response = client.post("/api/campaign/generate", json=payload)
    assert response.status_code == 422

def test_campaign_generate_empty_string():
    payload = {
        "prompt": "", # Empty prompt not allowed
        "minAge": 18,
        "maxAge": 45,
        "gender": "Female",
        "freq": "Everyday",
        "category": "Promotions"
    }
    response = client.post("/api/campaign/generate", json=payload)
    assert response.status_code == 422

# DIG-8 Tests: Publish Campaign
def test_campaign_publish_no_account_connected():
    # Attempt to publish with an unknown tenant_id
    payload = {
        "message": "Test message",
        "tenant_id": 9999
    }
    response = client.post("/api/campaign/publish", json=payload)
    assert response.status_code == 400
    assert "No Meta account connected" in response.json()["detail"]

def test_campaign_publish_mock_success(monkeypatch):
    # We need to simulate a connected MetaAccount in the database.
    # Since we use an in-memory or a real DB without mocking get_db here easily,
    # let's mock the get_db dependency directly.
    from db.schema import MetaAccount
    
    class MockQuery:
        def filter_by(self, **kwargs):
            return self
        def order_by(self, *args, **kwargs):
            return self
        def first(self):
            return MetaAccount(tenant_id=1, page_id="pending_page_selection", page_name="Test", access_token="token")

    class MockSession:
        def query(self, *args, **kwargs):
            return MockQuery()
        def add(self, *args, **kwargs):
            pass
        def commit(self, *args, **kwargs):
            pass

    from db.database import get_db
    app.dependency_overrides[get_db] = lambda: MockSession()
    
    payload = {
        "message": "Test message",
        "tenant_id": 1
    }
    response = client.post("/api/campaign/publish", json=payload)
    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert "Mock published" in response.json()["message"]
    
    app.dependency_overrides.clear()

def test_campaign_publish_live_flow(monkeypatch):
    from db.schema import MetaAccount
    
    class MockQuery:
        def filter_by(self, **kwargs):
            return self
        def order_by(self, *args, **kwargs):
            return self
        def first(self):
            return MetaAccount(tenant_id=1, page_id="123456789", page_name="Real Page", access_token="token123")

    class MockSession:
        def query(self, *args, **kwargs):
            return MockQuery()
        def add(self, *args, **kwargs):
            pass
        def commit(self, *args, **kwargs):
            pass

    from db.database import get_db
    app.dependency_overrides[get_db] = lambda: MockSession()
    
    # Mock publish_to_facebook
    monkeypatch.setattr("main.publish_to_facebook", lambda req: {"id": "fb_post_999"})

    payload = {
        "message": "Test live post",
        "image_url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
        "tenant_id": 1
    }
    response = client.post("/api/campaign/publish", json=payload)
    assert response.status_code == 200
    res_data = response.json()
    assert res_data["status"] == "success"
    assert res_data["fb_response"]["id"] == "fb_post_999"
    
    app.dependency_overrides.clear()

def test_calendar_events():
    response = client.get("/api/calendar/events")
    assert response.status_code == 200
    events = response.json()
    assert isinstance(events, list)
    assert len(events) > 0
    # Verify we have Makara Sankranti
    sankranti = [e for e in events if e["name"] == "Makara Sankranti"]
    assert len(sankranti) == 1
    assert sankranti[0]["date"] == "2026-01-15"

def test_timezone_inference():
    from main import infer_timezone_from_location
    assert infer_timezone_from_location("Bengaluru, Karnataka, India") == "Asia/Kolkata"
    assert infer_timezone_from_location("New York City, NY") == "America/New_York"
    assert infer_timezone_from_location("London, UK") == "Europe/London"
    assert infer_timezone_from_location("Tokyo, Japan") == "Asia/Tokyo"
    assert infer_timezone_from_location(None) == "Asia/Kolkata"


# ============================================================
# REGRESSION TESTS: Meta/Facebook Integration
# Prevents a repeat of the bug where the /connect endpoint's
# DB save code was accidentally made unreachable dead code
# (a disconnect_platform route was inserted before the commit).
# ============================================================

def test_meta_connect_saves_to_db(monkeypatch):
    """
    REGRESSION: Verify that POST /api/meta/connect actually persists the
    MetaAccount record to the database. If this test fails, it means
    the DB commit in connect_meta_account() became unreachable again.
    """
    from db.schema import MetaAccount

    saved_accounts = []

    class MockQuery:
        def filter_by(self, **kwargs):
            return self
        def order_by(self, *args, **kwargs):
            return self
        def first(self):
            return None  # Simulate no existing account

    class MockSession:
        def query(self, *args, **kwargs):
            return MockQuery()
        def add(self, obj):
            saved_accounts.append(obj)
        def commit(self):
            pass
        def refresh(self, obj):
            pass

    # Skip token exchange by ensuring META_APP_ID is blank
    monkeypatch.delenv("META_APP_ID", raising=False)
    monkeypatch.delenv("META_APP_SECRET", raising=False)

    # Stub out Instagram lookup (not needed here)
    monkeypatch.setattr("api.meta.get_instagram_accounts", lambda page_id, token: {})

    from db.database import get_db
    app.dependency_overrides[get_db] = lambda: MockSession()

    payload = {
        "tenant_id": 42,
        "page_id": "123456789",
        "page_name": "DigiM Test Page",
        "access_token": "EAAtest_short_lived_token"
    }
    response = client.post("/api/meta/connect", json=payload)

    app.dependency_overrides.clear()

    assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"
    data = response.json()
    assert data.get("status") == "success", f"Expected status=success, got: {data}"
    # This is the critical assertion: a MetaAccount must have been added to the DB
    assert len(saved_accounts) == 1, (
        "REGRESSION DETECTED: /api/meta/connect did not save a MetaAccount to the DB. "
        "The DB commit code may have become dead/unreachable code again."
    )
    assert saved_accounts[0].page_id == "123456789"
    assert saved_accounts[0].page_name == "DigiM Test Page"


def test_meta_status_returns_connected_when_account_exists(monkeypatch):
    """
    REGRESSION: Verify that GET /api/meta/status returns connected=True
    when a MetaAccount row exists for the given tenant_id.
    If this returns connected=False when an account exists, the status
    endpoint has a filtering/query bug.
    """
    from db.schema import MetaAccount

    mock_account = MetaAccount(
        tenant_id=1,
        page_id="111222333",
        page_name="My Business Page",
        access_token="non_expiring_token",
        ig_user_id="ig_999"
    )

    class MockQuery:
        def filter_by(self, **kwargs):
            return self
        def order_by(self, *args, **kwargs):
            return self
        def first(self):
            return mock_account

    class MockSession:
        def query(self, *args, **kwargs):
            return MockQuery()

    from db.database import get_db
    app.dependency_overrides[get_db] = lambda: MockSession()

    response = client.get("/api/meta/status?tenant_id=1")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert data["connected"] is True, "Status endpoint should return connected=True when account exists in DB"
    assert data["page_name"] == "My Business Page"
    assert data["has_instagram"] is True


def test_meta_status_returns_disconnected_when_no_account(monkeypatch):
    """
    Verify that GET /api/meta/status returns connected=False when no account.
    """
    class MockQuery:
        def filter_by(self, **kwargs):
            return self
        def order_by(self, *args, **kwargs):
            return self
        def first(self):
            return None

    class MockSession:
        def query(self, *args, **kwargs):
            return MockQuery()

    from db.database import get_db
    app.dependency_overrides[get_db] = lambda: MockSession()

    response = client.get("/api/meta/status?tenant_id=9999")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()
    assert data["connected"] is False


def test_meta_disconnect_removes_account(monkeypatch):
    """
    REGRESSION: Verify that POST /api/meta/disconnect actually deletes the record.
    Also ensures disconnect is not accidentally conflated with connect.
    """
    from db.schema import MetaAccount

    deleted = []
    mock_account = MetaAccount(
        tenant_id=1, page_id="111", page_name="Page", access_token="tok"
    )

    class MockQuery:
        def filter_by(self, **kwargs):
            return self
        def order_by(self, *args, **kwargs):
            return self
        def first(self):
            return mock_account

    class MockSession:
        def query(self, *args, **kwargs):
            return MockQuery()
        def delete(self, obj):
            deleted.append(obj)
        def commit(self):
            pass

    from db.database import get_db
    app.dependency_overrides[get_db] = lambda: MockSession()

    response = client.post("/api/meta/disconnect?tenant_id=1&platform=all")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert len(deleted) == 1, "disconnect should have deleted the MetaAccount record"


def test_google_login_creates_isolated_tenant_without_piggybacking():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from db.schema import Base, Tenant, MetaAccount
    from api.auth import login_via_google

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    # Seed demo tenant 1
    t1 = Tenant(id=1, name="Demo Tenant", email="demo@tenant1.com", google_sso_id=None)
    db.add(t1)
    db.add(MetaAccount(tenant_id=1, page_id="p123", access_token="tok1", page_name="Page 1"))
    db.commit()

    # Client 1 logs in
    p1 = {"email": "client1@test.com", "name": "Client 1", "sub": "sub_101"}
    r1 = login_via_google(token_payload=p1, db=db)
    assert r1.tenant_id == 2, f"Expected tenant 2, got {r1.tenant_id}"

    # Verify tenant 1 is untouched
    t1_check = db.query(Tenant).filter_by(id=1).first()
    assert t1_check.email == "demo@tenant1.com"
    assert t1_check.google_sso_id is None

    # Client 2 logs in
    p2 = {"email": "client2@test.com", "name": "Client 2", "sub": "sub_102"}
    r2 = login_via_google(token_payload=p2, db=db)
    assert r2.tenant_id == 3, f"Expected tenant 3, got {r2.tenant_id}"

    # Verify no tokens leaked to tenant 2 or 3
    assert db.query(MetaAccount).filter_by(tenant_id=2).first() is None
    assert db.query(MetaAccount).filter_by(tenant_id=3).first() is None


def test_meta_instagram_scheduling_and_publishing_pipeline(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from db.schema import Base, Tenant, MetaAccount, Campaign
    from db.database import get_db
    import datetime

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    # 1. Setup tenant & Meta account with Instagram
    t = Tenant(id=20, name="Auto Hub", email="autohub@test.com")
    m = MetaAccount(tenant_id=20, page_id="fb_page_20", page_name="Auto Page", access_token="tok_meta_20", ig_user_id="ig_auto_20")
    db.add(t)
    db.add(m)
    db.commit()

    # 2. Check status returns connected + has_instagram
    res_status = client.get("/api/meta/status?tenant_id=20")
    assert res_status.status_code == 200
    assert res_status.json()["connected"] is True
    assert res_status.json()["has_instagram"] is True

    # 3. Schedule post with Instagram enabled
    future = (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat()
    sched_payload = {
        "message": "Future Promo!",
        "image_url": "https://example.com/car.jpg",
        "publish_to_instagram": True,
        "scheduled_time": future,
        "tenant_id": 20
    }
    res_sched = client.post("/api/campaign/publish", json=sched_payload)
    assert res_sched.status_code == 200
    assert res_sched.json()["status"] == "scheduled"

    # Verify persisted in DB
    camp = db.query(Campaign).filter_by(tenant_id=20).first()
    assert camp.status == "scheduled"
    assert camp.publish_to_instagram is True

    # 4. Direct publish to FB + IG
    monkeypatch.setattr("main.publish_to_facebook", lambda req: {"id": "fb_ok_20"})
    monkeypatch.setattr("api.meta.publish_to_instagram", lambda req: {"id": "ig_ok_20"})

    live_payload = {
        "message": "Instant Flash Sale!",
        "image_url": "https://example.com/car_instant.jpg",
        "publish_to_instagram": True,
        "tenant_id": 20
    }
    res_live = client.post("/api/campaign/publish", json=live_payload)
    assert res_live.status_code == 200
    assert res_live.json()["status"] == "success"
    assert res_live.json()["fb_response"]["id"] == "fb_ok_20"
    assert res_live.json()["ig_response"]["id"] == "ig_ok_20"

    app.dependency_overrides.clear()


def test_task_webhook_publish_scheduled_endpoint(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from db.schema import Base, Tenant, MetaAccount, Campaign
    from db.database import get_db
    import datetime

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    # 1. Setup tenant & Meta account
    t = Tenant(id=30, name="Task Test Tenant", email="task@test.com")
    m = MetaAccount(tenant_id=30, page_id="page_tasks_30", page_name="Task Page", access_token="tok_30", ig_user_id="ig_30")
    db.add(t)
    db.add(m)
    db.commit()

    # 2. Create a scheduled campaign
    post = Campaign(
        tenant_id=30,
        prompt="Test Prompt",
        category="Direct",
        min_age=18,
        max_age=65,
        gender="All",
        generated_text="Scheduled post for webhook trigger",
        visual_suggestion="https://example.com/photo.jpg",
        scheduled_time=datetime.datetime.utcnow(),
        status="scheduled",
        publish_to_facebook=True,
        publish_to_instagram=True
    )
    db.add(post)
    db.commit()
    db.refresh(post)

    # 3. Mock publish handlers
    monkeypatch.setattr("main.publish_to_facebook", lambda req: {"id": "fb_task_done"})
    monkeypatch.setattr("api.meta.publish_to_instagram", lambda req: {"id": "ig_task_done"})

    # 4. Trigger Webhook endpoint /api/tasks/publish-scheduled
    webhook_payload = {
        "campaign_id": post.id,
        "tenant_id": 30
    }
    response = client.post("/api/tasks/publish-scheduled", json=webhook_payload)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "success"
    assert data["campaign_id"] == post.id
    assert data["fb_response"]["id"] == "fb_task_done"
    assert data["ig_response"]["id"] == "ig_task_done"

    # Verify campaign status is now published
    db.expire_all()
    post_in_db = db.query(Campaign).filter_by(id=post.id).first()
    assert post_in_db.status == "published"

    # 5. Verify Idempotency - triggering again should skip cleanly
    res_second = client.post("/api/tasks/publish-scheduled", json=webhook_payload)
    assert res_second.status_code == 200
    assert res_second.json()["status"] == "skipped"

    app.dependency_overrides.clear()


def test_superadmin_auth_and_management_api(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from db.schema import Base, Tenant, MetaAccount, Campaign
    from db.database import get_db

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    # Seed 2 tenants with campaigns and integrations
    t1 = Tenant(id=1, name="Client Alpha", email="alpha@client.com", brand_url="https://alpha.com")
    m1 = MetaAccount(tenant_id=1, page_id="fb_alpha", page_name="Alpha Page", access_token="tok_alpha", ig_user_id="ig_alpha")
    c1 = Campaign(tenant_id=1, prompt="Promo Alpha", category="Direct", status="published")

    t2 = Tenant(id=2, name="Client Beta", email="beta@client.com", whatsapp_phone_number_id="wa_9876", whatsapp_access_token="tok_wa")
    c2 = Campaign(tenant_id=2, prompt="Promo Beta", category="Festive", status="scheduled")

    db.add_all([t1, m1, c1, t2, c2])
    db.commit()

    # 1. Login with wrong password -> 401
    bad_login = client.post("/api/superadmin/login", json={"password": "wrong-password"})
    assert bad_login.status_code == 401

    # 2. Login with correct password -> 200 & get token
    good_login = client.post("/api/superadmin/login", json={"password": "digim-superadmin-2026!"})
    assert good_login.status_code == 200
    token = good_login.json()["token"]
    assert token is not None

    headers = {"Authorization": f"Bearer {token}"}

    # 3. Verify session
    verify_res = client.get("/api/superadmin/verify", headers=headers)
    assert verify_res.status_code == 200

    # 4. Overview
    overview_res = client.get("/api/superadmin/overview", headers=headers)
    assert overview_res.status_code == 200
    ov = overview_res.json()
    assert ov["tenants"]["total"] == 2
    assert ov["campaigns"]["total"] == 2
    assert ov["integrations"]["connected_meta_pages"] == 1
    assert ov["integrations"]["connected_whatsapp"] == 1

    # 5. List all tenants
    tenants_res = client.get("/api/superadmin/tenants", headers=headers)
    assert tenants_res.status_code == 200
    tenants_list = tenants_res.json()
    assert len(tenants_list) == 2
    
    alpha = [t for t in tenants_list if t["id"] == 1][0]
    assert alpha["name"] == "Client Alpha"
    assert alpha["meta"]["connected"] is True
    assert alpha["meta"]["page_name"] == "Alpha Page"
    assert alpha["campaigns"]["published"] == 1

    beta = [t for t in tenants_list if t["id"] == 2][0]
    assert beta["name"] == "Client Beta"
    assert beta["whatsapp"]["connected"] is True
    assert beta["whatsapp"]["phone_number_id"] == "wa_9876"
    assert beta["campaigns"]["scheduled"] == 1

    # 6. Tenant details drilldown
    detail_res = client.get("/api/superadmin/tenants/1", headers=headers)
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["tenant_id"] == 1
    assert len(detail["campaigns"]) == 1

    app.dependency_overrides.clear()


def test_meta_instagram_story_publishing_pipeline(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from db.schema import Base, Tenant, MetaAccount, Campaign
    from db.database import get_db

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    t = Tenant(id=25, name="Saree Haven", email="saree@test.com")
    m = MetaAccount(tenant_id=25, page_id="fb_page_25", page_name="Saree Page", access_token="tok_meta_25", ig_user_id="ig_saree_25")
    db.add(t)
    db.add(m)
    db.commit()

    captured_ig_req = []
    def mock_publish_to_instagram(req):
        captured_ig_req.append(req)
        return {"id": "story_ig_container_123"}

    monkeypatch.setattr("main.publish_to_facebook", lambda req: {"id": "story_fb_post_123"})
    monkeypatch.setattr("api.meta.publish_to_instagram", mock_publish_to_instagram)

    story_payload = {
        "message": "Diwali Special Story",
        "image_url": "https://example.com/saree_story.jpg",
        "format": "story",
        "publish_to_instagram": True,
        "publish_to_facebook": True,
        "tenant_id": 25
    }

    res = client.post("/api/campaign/publish", json=story_payload)
    assert res.status_code == 200
    assert res.json()["status"] == "success"
    assert len(captured_ig_req) == 1
    # Verify stories media_type and empty caption passed to Meta
    assert captured_ig_req[0].media_type == "STORIES"
    assert captured_ig_req[0].caption == ""

    app.dependency_overrides.clear()


def test_meta_instagram_reel_publishing_pipeline(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from db.schema import Base, Tenant, MetaAccount
    from db.database import get_db

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    t = Tenant(id=30, name="Kanchipuram Silks", email="kanchi@test.com")
    m = MetaAccount(tenant_id=30, page_id="fb_page_30", page_name="Kanchi Page", access_token="tok_meta_30", ig_user_id="ig_kanchi_30")
    db.add(t)
    db.add(m)
    db.commit()

    captured_ig_req = []
    captured_fb_req = []
    def mock_publish_to_instagram(req):
        captured_ig_req.append(req)
        return {"id": "reel_ig_container_999"}

    def mock_publish_to_facebook(req):
        captured_fb_req.append(req)
        return {"id": "reel_fb_video_999"}

    monkeypatch.setattr("main.publish_to_facebook", mock_publish_to_facebook)
    monkeypatch.setattr("api.meta.publish_to_instagram", mock_publish_to_instagram)

    reel_payload = {
        "message": "Watch our artisans weave pure Kanchipuram silk ✨",
        "video_url": "https://example.com/saree_craft_reel.mp4",
        "cover_url": "https://example.com/saree_cover.jpg",
        "format": "reel",
        "publish_to_instagram": True,
        "publish_to_facebook": True,
        "tenant_id": 30
    }

    res = client.post("/api/campaign/publish", json=reel_payload)
    assert res.status_code == 200
    assert res.json()["status"] == "success"
    assert len(captured_ig_req) == 1
    # Verify reels media_type, caption and video_url passed to Meta
    assert captured_ig_req[0].media_type == "REELS"
    assert captured_ig_req[0].video_url == "https://example.com/saree_craft_reel.mp4"
    assert captured_ig_req[0].cover_url == "https://example.com/saree_cover.jpg"
    assert "pure Kanchipuram silk" in captured_ig_req[0].caption

    # Verify Facebook received video_url
    assert len(captured_fb_req) == 1
    assert captured_fb_req[0].video_url == "https://example.com/saree_craft_reel.mp4"

    app.dependency_overrides.clear()

def test_meta_instagram_video_story_publishing_pipeline(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from db.schema import Base, Tenant, MetaAccount
    from db.database import get_db

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        session = TestingSessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db

    t = Tenant(id=27, name="Video Story Shop", email="vidstory@test.com")
    m = MetaAccount(tenant_id=27, page_id="fb_page_27", page_name="Story Page", access_token="tok_meta_27", ig_user_id="ig_story_27")
    db.add(t)
    db.add(m)
    db.commit()

    captured_ig_req = []
    def mock_publish_to_instagram(req):
        captured_ig_req.append(req)
        return {"id": "video_story_ig_container_123"}

    captured_fb_req = []
    def mock_publish_to_facebook(req):
        captured_fb_req.append(req)
        return {"id": "video_story_fb_post_123"}

    monkeypatch.setattr("main.publish_to_facebook", mock_publish_to_facebook)
    monkeypatch.setattr("api.meta.publish_to_instagram", mock_publish_to_instagram)

    video_story_payload = {
        "message": "Exclusive Video Story",
        "video_url": "https://example.com/diwali_story_clip.mp4",
        "image_url": "https://example.com/diwali_story_poster.jpg",
        "format": "story",
        "publish_to_instagram": True,
        "publish_to_facebook": True,
        "tenant_id": 27
    }

    res = client.post("/api/campaign/publish", json=video_story_payload)
    assert res.status_code == 200
    assert res.json()["status"] == "success"
    assert len(captured_ig_req) == 1
    assert captured_ig_req[0].media_type == "STORIES"
    assert captured_ig_req[0].video_url == "https://example.com/diwali_story_clip.mp4"
    assert captured_ig_req[0].caption == ""

    assert len(captured_fb_req) == 1
    assert captured_fb_req[0].video_url == "https://example.com/diwali_story_clip.mp4"

    app.dependency_overrides.clear()

def test_voiceover_script_generation():
    # Test English
    res_en = client.post("/api/campaign/voiceover-script", json={"text": "Diwali Offer", "language": "en", "shop_name": "Lakshmi Silks"})
    assert res_en.status_code == 200
    assert "Lakshmi Silks" in res_en.json()["script"]
    assert res_en.json()["language"] == "en"

    # Test Kannada
    res_kn = client.post("/api/campaign/voiceover-script", json={"text": "Saree Offer", "language": "kn", "shop_name": "Lakshmi Silks"})
    assert res_kn.status_code == 200
    assert "Lakshmi Silks" in res_kn.json()["script"]
    assert res_kn.json()["language"] == "kn"

    # Test Hindi
    res_hi = client.post("/api/campaign/voiceover-script", json={"text": "New Collection", "language": "hi", "shop_name": "Lakshmi Silks"})
    assert res_hi.status_code == 200
    assert "Lakshmi Silks" in res_hi.json()["script"]
    assert res_hi.json()["language"] == "hi"

def test_synthesize_voiceover_endpoint():
    res = client.post("/api/campaign/synthesize-voiceover", json={
        "text": "ನಮಸ್ಕಾರ! ಲಕ್ಷ್ಮಿ ಟೆಕ್ಸ್‌ಟೈಲ್ಸ್‌ಗೆ ಸ್ವಾಗತ.",
        "language": "kn",
        "gender": "female",
        "shop_name": "Lakshmi Silks"
    })
    assert res.status_code == 200
    assert res.json()["status"] in ["success", "fallback"]


def test_generate_avatar_reel_endpoint(monkeypatch):
    import main as main_mod
    monkeypatch.setattr(
        main_mod,
        "generate_ai_image",
        lambda payload: {"status": "success", "urls": ["https://example.com/mock_presenter.jpg"], "url": "https://example.com/mock_presenter.jpg"}
    )
    for gender in ("female", "male"):
        res = client.post("/api/campaign/generate-avatar-reel", json={
            "tenant_id": 1,
            "avatar_gender": gender,
            "business_name": "Lakshmi Silks",
            "business_type": "festive silk sarees",
            "script": "Welcome to Lakshmi Silks!",
            "language": "en"
        })
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["status"] == "success"
        assert data["gender"] == gender
        assert data["avatar_url"] == "https://example.com/mock_presenter.jpg"


def test_save_video_to_library_endpoint():
    res = client.post("/api/assets/save-to-library", json={
        "tenant_id": 1,
        "image_url": "https://example.com/sample_reel.mp4",
        "file_type": "video"
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "success"
    assert data["file_type"] == "video"


def test_publish_now_creates_published_campaign_for_calendar(monkeypatch):
    import main as main_mod
    monkeypatch.setattr(main_mod, "publish_to_facebook", lambda req: {"id": "fb_mock_123"})
    res = client.post("/api/campaign/publish", json={
        "tenant_id": 1,
        "message": "Immediate Diwali Post Now Test",
        "publish_to_facebook": True,
        "publish_to_instagram": False,
        "format": "post"
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "success"
    assert data.get("campaign_id") is not None

    list_res = client.get("/api/campaigns?tenant_id=1")
    assert list_res.status_code == 200
    items = list_res.json()
    matched = [c for c in items if c["id"] == data["campaign_id"]]
    assert len(matched) == 1
    assert matched[0]["status"] == "published"
    assert matched[0]["scheduled_time"] is not None


def test_generate_image_with_reference_images(monkeypatch):
    import base64
    from types import SimpleNamespace
    import main as main_mod

    captured_contents = []
    fake_png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

    class FakeModels:
        def generate_content(self, model, contents):
            captured_contents.append(contents)
            return SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[SimpleNamespace(inline_data=SimpleNamespace(data=fake_png))]
                        )
                    )
                ]
            )

    class FakeGenaiClient:
        def __init__(self, api_key):
            self.models = FakeModels()

    monkeypatch.setenv("FAL_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key")
    monkeypatch.setattr(main_mod.genai, "Client", FakeGenaiClient)
    monkeypatch.setattr(main_mod, "upload_to_gcs", lambda fp, dest: f"/api/temp_assets/raw/{fp.split('/')[-1]}")

    sample_data_url = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    res = client.post("/api/campaign/generate-image", json={
        "prompt": "Festive silk saree boutique showcase",
        "num_images": 1,
        "format_type": "story",
        "reference_images": [sample_data_url]
    })
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "success"
    assert len(captured_contents) == 1
    assert isinstance(captured_contents[0], list)
    assert len(captured_contents[0]) == 2  # 1 reference Part + 1 prompt string


def test_generate_i2v_reel_endpoint(monkeypatch):
    import base64
    from types import SimpleNamespace
    import main as main_mod

    monkeypatch.setattr(
        main_mod,
        "generate_ai_image",
        lambda payload: {"status": "success", "urls": ["https://example.com/hero_scene.jpg"], "url": "https://example.com/hero_scene.jpg"}
    )
    monkeypatch.setenv("MODAL_I2V_URL", "https://example.modal.run")

    class FakeResp:
        def __init__(self, status_code, content=b"", json_data=None):
            self.status_code = status_code
            self.content = content
            self._json = json_data or {}
        def json(self):
            return self._json

    fake_mp4 = base64.b64encode(b"fake_mp4_bytes").decode("utf-8")
    import requests as req_lib
    monkeypatch.setattr(req_lib, "get", lambda url, timeout=20: FakeResp(200, content=b"fake_jpg_bytes"))
    monkeypatch.setattr(req_lib, "post", lambda url, json=None, timeout=240: FakeResp(200, json_data={"status": "success", "video_base64": fake_mp4}))

    res = client.post("/api/campaign/generate-i2v-reel", json={
        "prompt": "Festive Kanjeevaram silk saree showcase",
        "motion_bucket_id": 127,
        "fps": 7
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "success"
    assert data["mode"] == "i2v_mp4"
    assert data["video_url"].startswith("/api/temp_assets/raw/")
    assert data["video_url"].endswith(".mp4")


def test_upload_asset_handles_list_ai_tags(monkeypatch):
    import io
    import main as main_mod

    monkeypatch.setattr(
        main_mod,
        "auto_tag_media_asset",
        lambda fp, ft="image": {
            "ai_tags": ["menswear", "tailoring", "suits"],
            "ai_description": "Formal menswear store display"
        }
    )
    monkeypatch.setattr(main_mod, "upload_to_gcs", lambda fp, dest: f"/api/assets/raw/{fp.split('/')[-1]}")

    tiny_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    res = client.post(
        "/api/assets/upload?tenant_id=2",
        files={"file": ("store-front.png", io.BytesIO(tiny_png), "image/png")}
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "success"
    assert data["ai_tags"] == "menswear, tailoring, suits"


def test_delete_asset_by_id():
    save_res = client.post("/api/assets/save-to-library", json={
        "tenant_id": 77,
        "image_url": "https://example.com/abcdef_unique_photo.jpg",
        "file_type": "image"
    })
    assert save_res.status_code == 200
    list_res = client.get("/api/assets?tenant_id=77")
    assert list_res.status_code == 200
    items = list_res.json()
    assert len(items) >= 1
    asset_id = items[0]["id"]

    del_res = client.delete(f"/api/assets/{asset_id}?tenant_id=77")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] >= 1

    after_res = client.get("/api/assets?tenant_id=77")
    assert all(a["id"] != asset_id for a in after_res.json())


def test_generate_storyboard_reel_endpoint(monkeypatch):
    import base64
    from types import SimpleNamespace
    import main as main_mod
    import requests as req_lib

    class FakeModels:
        def generate_content(self, model, contents):
            return SimpleNamespace(
                text='{"scenes": ["Groom enters showroom", "Tailor adjusts suit jacket"], "voiceover": "Welcome to Raymond."}'
            )

    class FakeGenaiClient:
        def __init__(self, api_key):
            self.models = FakeModels()

    class FakeResp:
        def __init__(self, status_code, json_data):
            self.status_code = status_code
            self._json = json_data
        def json(self):
            return self._json

    fake_mp4 = base64.b64encode(b"fake_wan_mp4").decode("utf-8")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key")
    monkeypatch.setenv("MODAL_WAN_URL", "https://example-wan.modal.run")
    monkeypatch.setattr(main_mod.genai, "Client", FakeGenaiClient)
    monkeypatch.setattr(main_mod, "synthesize_voiceover", lambda req: {"status": "success", "audio_url": "data:audio/mp3;base64,ZmFrZQ=="})
    monkeypatch.setattr(req_lib, "post", lambda url, json=None, timeout=480: FakeResp(200, {"status": "success", "video_base64": fake_mp4, "scene_count": 2}))

    res = client.post("/api/campaign/generate-storyboard-reel", json={
        "prompt": "Indian groom shopping for a wedding suit at Raymond",
        "business_name": "Raymond",
        "num_scenes": 2,
        "language": "en",
        "gender": "male",
        "include_voiceover": True
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "success"
    assert data["mode"] == "wan_mp4"
    assert len(data["scenes"]) == 2
    assert data["video_url"].startswith("/api/temp_assets/raw/")
