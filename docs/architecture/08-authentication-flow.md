# Diagram 8: Authentication and Request Security

## Purpose
This document details the dual authentication architecture, credential hashing model, multi-client tenant scoping, and authorization checks implemented in EventFlow AI across [`apps/common/`](file:///d:/eventflow-ai/apps/common/).

---

## Authentication and Authorization Flow Diagram

```mermaid
flowchart TD
    %% Styling
    classDef clientStyle fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0369a1;
    classDef authStyle fill:#fef3c7,stroke:#d97706,stroke-width:2px,color:#b45309;
    classDef dbStyle fill:#ecfdf5,stroke:#059669,stroke-width:2px,color:#047857;
    classDef scopeStyle fill:#fae8ff,stroke:#c026d3,stroke-width:2px,color:#a21caf;

    subgraph Principals["1. Request Principals"]
        BrowserUser["Web User / Operator<br/>(React Frontend SPA)"]:::clientStyle
        ServiceProducer["Microservice / Script<br/>(Backend Event Producer)"]:::clientStyle
    end

    subgraph AuthLayer["2. Django REST Framework Authentication Tier"]
        AuthRouter{"Authentication Router<br/>(DEFAULT_AUTHENTICATION_CLASSES)"}:::authStyle
        
        SessionAuth["SessionAuthentication<br/>(Cookie: sessionid + csrftoken)"]:::authStyle
        BearerAuth["APIClientAuthentication<br/>(Header: Bearer <client_uuid>.<secret>)"]:::authStyle
    end

    subgraph Verification["3. Credential Verification"]
        SessionCheck{"Valid Active Session?"}:::authStyle
        SplitToken["Split Bearer Token<br/>client_uuid & raw_secret"]:::authStyle
        LookupClient["Query APIClient by client_uuid<br/>WHERE revoked_at IS NULL"]:::dbStyle
        HashCheck{"check_password(raw_secret, secret_hash)?"}:::authStyle
        DummyCheck["check_password(raw_secret, DUMMY_HASH)<br/>(Constant-Time Timing Attack Mitigation)"]:::authStyle
    end

    subgraph PermissionTier["4. Permission & Scope Authorization"]
        PermCheck{"IsAuthenticated?"}:::scopeStyle
        CanViewAnalyticsCheck{"Has --analytics-access?"}:::scopeStyle
        ScopeFilter["resolve_client_filter(request)<br/>Inject Tenant Q Filter into Queryset"]:::scopeStyle
    end

    subgraph DatabaseTier["5. Protected Database Resources"]
        DB[(PostgreSQL 16 Database)]:::dbStyle
    end

    %% Routing
    BrowserUser -->|"Cookie: sessionid=...<br/>Header: X-CSRFToken=..."| AuthRouter
    ServiceProducer -->|"Header: Authorization: Bearer <uuid>.<secret>"| AuthRouter

    AuthRouter -->|Cookie Present| SessionAuth
    AuthRouter -->|Bearer Header Present| BearerAuth

    %% Session Validation
    SessionAuth --> SessionCheck
    SessionCheck -->|Valid| SetUserContext["Set request.user = User Instance"]
    SessionCheck -->|Invalid / Expired| AuthFailed["401 Unauthorized"]

    %% Bearer Token Validation
    BearerAuth --> SplitToken
    SplitToken --> LookupClient
    LookupClient -->|Client Found| HashCheck
    LookupClient -->|Client Not Found / Revoked| DummyCheck
    DummyCheck --> AuthFailed

    HashCheck -->|Secret Matches| SetClientContext["Set request.user = APIClient Instance"]
    HashCheck -->|Secret Mismatch| AuthFailed

    %% Authorization
    SetUserContext --> PermCheck
    SetClientContext --> PermCheck

    PermCheck -->|Pass| ScopeFilter
    PermCheck -->|Fail| AuthFailed

    %% Analytics Permission Gate
    ScopeFilter -->|If Accessing /analytics/lifecycle| CanViewAnalyticsCheck
    CanViewAnalyticsCheck -->|client.can_view_analytics == True| AllowedQuery["Execute Scoped DB Query"]
    CanViewAnalyticsCheck -->|False| Forbidden["403 Forbidden"]

    %% Database Execution
    ScopeFilter --> AllowedQuery
    AllowedQuery --> DB
```

---

## Dual Authentication Modes

EventFlow AI employs two purpose-built authentication schemes:

### 1. Bearer API Client Authentication (`APIClientAuthentication`)
Designed for **service-to-service automation** (microservices, event producers, automated test runners):
- **Header Format**: `Authorization: Bearer <client-uuid>.<client-secret>`
- **Storage Model**: The raw secret is **never stored** in the database. Secrets are 256-bit random values (`secrets.token_urlsafe(32)`), so only their SHA-256 digest (`sha256$<hex>`) is persisted. A slow password hash adds no protection for a value that cannot be guessed, and it cost ~370 ms of CPU on every API request (see the [load-test report](../load-test-report.md)). Digests are compared with `hmac.compare_digest`. User passwords keep Django's slow hasher.
- **Legacy Keys**: Keys created before the switch still have a PBKDF2 hash. They keep working, and the first successful request replaces the stored hash with the SHA-256 digest. Rolling the code back past this change would make upgraded keys invalid, so rotate keys if you ever need to roll back.
- **Timing Attack Defense**: If a client UUID does not exist or has been revoked, `APIClientAuthentication` still verifies the secret against a precomputed dummy digest (`_DUMMY_SECRET_HASH`), so unknown and known client IDs do the same hashing work.
- **Rate Limit**: Event ingestion (`POST /api/v1/events`, `POST /api/v1/events/batch`) is limited per client by `EVENT_INGEST_RATE_LIMIT` (default `600/minute`), counted in PostgreSQL so the limit holds across API workers.

### 2. Session Authentication (`SessionAuthentication`)
Designed for **interactive human operators** accessing the React SPA:
- **Endpoints**:
  - `POST /api/v1/auth/register` (User registration, auto-creates default `APIClient`)
  - `POST /api/v1/auth/login` (Establishes session, sets secure HTTP-only cookies)
  - `POST /api/v1/auth/logout` (Invalidates session)
  - `GET /api/v1/auth/me` (Returns authenticated user profile and owned client workspaces)
- **Protection**: Enforces Django CSRF validation (`X-CSRFToken` header) and `SameSite` cookie policies.

---

## Workspace Multi-Client Tenancy & Scoping (`apps/common/scope.py`)

In enterprise event platforms, data isolation between tenants is critical. EventFlow AI enforces query scoping at the ORM query level through `resolve_client_filter(request, prefix="client")`:

```python
def resolve_client_filter(request, prefix="client"):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return Q(pk__in=[])  # Deny all for anonymous

    if isinstance(user, APIClient):
        # Service token: strictly match client == APIClient
        return Q(**{prefix: user})

    if isinstance(user, User):
        if user.is_staff:
            return Q()  # Staff users can see across workspaces
        # Web user: match records owned by any APIClient belonging to this user
        owner_field = f"{prefix}__owner"
        return Q(**{owner_field: user})

    return Q(pk__in=[])
```

### Tenancy Guarantees:
1. **API Client Ingress**: An API client can only ever inspect and query records whose `client_id` matches its own primary key.
2. **User Workspace Isolation**: A logged-in user can view all entities owned by their active clients, but cannot access data belonging to other registered users.
3. **Workspace Filter Dropdown**: In the React dashboard, users owning multiple client workspaces (e.g. `Default Client` and `Test Client`) can selectively filter inventory, workflows, and orders by client workspace using `?client_id=<uuid>`.

---

## Implementation Status
- **Status**: Implemented and Verified.
- **Source Paths**:
  - Bearer Token Auth: [`apps/common/authentication.py`](file:///d:/eventflow-ai/apps/common/authentication.py)
  - Auth Views & Endpoints: [`apps/common/auth_views.py`](file:///d:/eventflow-ai/apps/common/auth_views.py), [`apps/common/auth_urls.py`](file:///d:/eventflow-ai/apps/common/auth_urls.py)
  - Tenancy & Scope Filters: [`apps/common/scope.py`](file:///d:/eventflow-ai/apps/common/scope.py)
  - Client Management CLI: [`apps/common/management/commands/client_credentials.py`](file:///d:/eventflow-ai/apps/common/management/commands/client_credentials.py)
  - Analytics Permission: [`apps/analytics/permissions.py`](file:///d:/eventflow-ai/apps/analytics/permissions.py)

