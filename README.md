# Image Traditional — Ethnic Wear Rental & Shop Management System

> **Domain:** Retail & Ethnic Wear Rental Business Management  
> **Physical Location Context:** Ahmedabad, Gujarat, India  
> **Architecture:** Python 3.11 • Flask 3.1.1 • MongoDB Atlas (Replica Set) • Leaflet.js • Chart.js • FPDF2 • WhatsApp Click-to-Chat Protocol  
> **Repository:** https://github.com/SpMandali108/Image_Traditional

---

## Table of Contents

1. [Executive Summary & Business Context](#1-executive-summary--business-context)
2. [Key Features & Business Capabilities](#2-key-features--business-capabilities)
3. [Website Performance & Organic Search (Google Search Console)](#3-website-performance--organic-search-google-search-console)
4. [Technology Stack](#4-technology-stack)
5. [System Architecture](#5-system-architecture)
   - [5.1 High-Level Architecture](#51-high-level-architecture)
   - [5.2 Request Lifecycle](#52-request-lifecycle)
6. [Core Business Workflows](#6-core-business-workflows)
   - [6.1 Booking Workflow](#61-booking-workflow)
   - [6.2 Availability Workflow](#62-availability-workflow)
   - [6.3 Payment Workflow](#63-payment-workflow)
   - [6.4 Invoice Workflow](#64-invoice-workflow)
   - [6.5 Customer Locality Mapping](#65-customer-locality-mapping)
7. [Database Design & Data Strategy](#7-database-design--data-strategy)
   - [7.1 Seasonal Cycle Partitioning](#71-seasonal-cycle-partitioning)
   - [7.2 Conceptual Data Model](#72-conceptual-data-model)
8. [Repository Structure](#8-repository-structure)
9. [Installation & Local Setup](#9-installation--local-setup)
   - [9.1 Prerequisites](#91-prerequisites)
   - [9.2 Step-by-Step Setup](#92-step-by-step-setup)
   - [9.3 Safe Environment Configuration](#93-safe-environment-configuration)
10. [Security Architecture & Governance](#10-security-architecture--governance)
11. [Verified Test Suites & Quality Assurance](#11-verified-test-suites--quality-assurance)
12. [Future Engineering Roadmap](#12-future-engineering-roadmap)
13. [License & Attribution](#13-license--attribution)

---

## 1. Executive Summary & Business Context

**Image Traditional** is a specialized clothing rental and retail business management web application engineered for an operating traditional garment enterprise in **Ahmedabad, Gujarat, India**.

### The Real Business Problem

Brick-and-mortar ethnic garment and stage costume rental businesses encounter distinct operational challenges:

1. **Intense Seasonal Demand Spikes:** During the 9–10 nights of the annual Hindu festival of **Navaratri**, hundreds of customers simultaneously book specific Chaniya Cholis and Kediyas across exact calendar dates. Preventing duplicate bookings on unique garments is critical to maintaining store credibility and avoiding customer conflict.
2. **Dual Rental Business Models:**
   - **Festival Rental Model:** Costumes are rented for discrete single nights or specific combinations of dates within the festival window. Availability is strictly calendar-date-dependent.
   - **Fancy Dress Rental Model:** School functions, cultural days, and costume competitions require date-range bookings (`start_date` to `end_date`), physical garment sizing (e.g., S, M, L, XL), and institutional tracking across participating schools.
3. **Multi-Item Customer Accounts:** Customers frequently rent multiple outfits across different dates or append additional family members to an existing booking over several store visits. Tracking running balances, partial cash advances, security deposits, and settlement dues manually creates accounting discrepancies.
4. **Physical Inventory Lifecycle:** Rental garments undergo wear and tear or are sold outright to customers. The system manages state transitions between *Active Rental*, *Temporarily Disabled*, and *Permanently Sold* states.

### Implemented Solution Scope

Image Traditional bridges customer-facing digital discovery with practical in-store operations:
- **Public Digital Catalogues:** Mobile-friendly, responsive web catalogues showcasing traditional Kediyas, Chaniya Cholis, and 20 themed Fancy Dress categories, backed by local search, responsive image galleries, and PWA synchronization APIs.
- **In-Store Administrative Suite:** Authenticated operations console covering date-based rental conflict detection, in-memory concurrency locking, cumulative balance calculations, dynamic seasonal cycle isolation, Leaflet-powered geospatial customer density maps, digital UPI QR code billing, 1-click WhatsApp Click-to-Chat (`wa.me`) invoice dispatch, and audit logging.
- **Companion Android Application:** Native Android (Kotlin) wrapper featuring in-app over-the-air (OTA) APK update checking served directly by the web service.

---

## 2. Key Features & Business Capabilities

The application implements a comprehensive set of capabilities designed for retail garment operations:

| Feature Area | Core Business Purpose | Architectural Responsibility | Status |
| :--- | :--- | :--- | :--- |
| **Public Catalogues** | Responsive browsing of Kediya, Choli, and 20 Fancy categories with image modals. | Public Catalogue Service | Operational |
| **Rental Booking Engine** | Multidate costume rental booking with conflict checking and balance calculations. | Booking & Reservation Service | Operational |
| **Rental Availability Check** | Public API to check garment availability by item code and date. | Availability Service & Rate Limiter | Operational |
| **Costume Manager** | Administrative inventory dashboard for item registration, group sizing, and status toggles. | Inventory Management Service | Operational |
| **Costume Selling Engine** | Transitions rental garments to permanently sold state with customer attribution. | Sales & Lifecycle Service | Operational |
| **Festival Calendar View** | Day-by-day festival grid view showing all bookings across the nights of Navaratri. | Scheduling & Calendar Module | Operational |
| **Multi-Page Calendar PDF** | Generates formatted PDF schedule of daily costume pickups for packaging. | Reporting & Document Generator | Operational |
| **Dynamic UPI QR Billing** | Generates merchant UPI QR codes and customer digital invoice pages. | Invoicing & Payment Module | Operational |
| **WhatsApp Bill Dispatch** | 1-click client-side dispatch of digital invoices, balance summaries, and store details via `wa.me`. | Client Messaging Integration | Operational |
| **Seasonal Cycle Manager** | Dynamic collection routing, cycle initialization, termination, and edit-locking. | Seasonal Lifecycle Controller | Operational |
| **Customer Directory & Map** | Geospatial concentration map with Leaflet.js displaying customer distribution by area. | Geospatial Analytics Service | Operational |
| **Fancy Dress Operations** | School-based costume rental management tracking issue and return states. | Institutional Rental Service | Operational |
| **Fancy Dress BI Dashboard** | Executive analytics with 8 primary Chart.js graphs, school rankings, and KPI summaries. | Business Intelligence Module | Operational |
| **Gemini AI BI Engine** | Anonymized KPI narrative summaries using Google Gemini with cached fallback heuristics. | AI Reporting Engine | Operational |
| **Android Companion App** | Native Android Kotlin client with in-app OTA APK version checking and download. | Mobile Operations Client | Operational |
| **Database Environment Isolation** | Startup guard enforcing database isolation between production and testing. | Environment Safety Layer | Operational |

### Public vs. Administrative Interfaces

To balance public accessibility with operational security, the application separates interfaces by access scope:

- **Public Catalogue Endpoints:** Customers can freely browse inventory at `/` (Home), `/kediya` (Traditional Men's Wear), `/choli` (Women's Chaniya Cholis), and `/catalogue/fancy/` (20 themed categories). Public availability check endpoints enable real-time booking inquiries protected by in-process rate limiting.
- **Administrative Operations Console:** Administrative functions (booking entry, inventory updates, payment processing, customer management, cycle configuration, and BI dashboards) require authenticated administrative sessions. Access is guarded by session middleware, and state-changing administrative operations require session validation.

---

## 3. Website Performance & Organic Search (Google Search Console)

The following performance metrics reflect externally supplied Google Search Console (GSC) reporting for the Image Traditional production web property.

### Google Search Console Snapshot

| Metric | Measured Value | Measurement Unit |
| :--- | :--- | :--- |
| **Total Clicks** | `596` | Verified user clicks from Google organic search |
| **Total Impressions** | `29K` | Search query impressions (*rounded value displayed in Search Console*) |
| **Average CTR** | `2.1%` | Click-Through Rate (`Clicks / Impressions`) |
| **Average Position** | `7.9` | Average organic search ranking position |
| **Chart Aggregation** | `Daily` | Search performance evaluated on daily intervals |
| **Reporting Period** | *Not supplied* | Exact date range not specified in provided Search Console snapshot |

> [!NOTE]
> **Reporting Governance & Integrity Disclaimers:**
> 1. **Attribution:** The metrics above originate strictly from Google Search Console and were supplied externally; they are not calculated internally by the Flask web application or MongoDB database.
> 2. **Clicks vs. Impressions:** Clicks measure distinct user interactions navigating to the website from Google search results. Impressions measure appearances in search results. Impressions must not be construed as site visits, unique visitors, or converted rental customers.
> 3. **Timeframe:** The reporting timeframe for this snapshot was not provided in the source artifact. Historical growth trends, comparison baselines, and revenue conversions cannot be inferred.
> 4. **Data Freshness:** These figures reflect the supplied screenshot snapshot and should be refreshed when updated verified Search Console exports become available.

---

## 4. Technology Stack

Every component listed below is verified by import statements, runtime configurations, package manifests, and source files.

| Layer | Technology | Specification | Purpose in System |
| :--- | :--- | :--- | :--- |
| **Language Runtime** | **Python** | `3.11.10` (Unified Deployment) | Backend execution runtime for application services. |
| **Web Framework** | **Flask** | `3.1.1` | Core WSGI application framework, routing, and request lifecycle. |
| **WSGI Server** | **Gunicorn** | `21.2.0` | Production HTTP process server. |
| **Database Engine** | **MongoDB Atlas** | `8.0` (Replica Set) | Document database providing durable persistence. |
| **Database Client** | **PyMongo** | `4.15.0` | Connection pooling, document querying, and write operations. |
| **DNS Resolution** | **dnspython** | `2.7.0` | Cluster SRV connection string resolution. |
| **TLS Certificates** | **certifi** | Verified Root CA | Secure SSL/TLS validation for remote database connections. |
| **Configuration** | **python-dotenv** | `1.1.0` | Environment variable parsing for secrets and settings. |
| **Template Engine** | **Jinja2** | `3.1.6` | Server-rendered responsive HTML views. |
| **Document Export** | **fpdf2** | Latest | Programmatic multi-page PDF generation for schedules and bills. |
| **Barcode / QR** | **qrcode** | `7.4.2` | Dynamic QR code generation for payments and links. |
| **Imaging Engine** | **Pillow (PIL)** | Latest | Image processing and graphic buffer manipulation. |
| **Data Export** | **openpyxl** | Latest | Dynamic spreadsheet generation for business analytics. |
| **Customer Messaging** | **WhatsApp Protocol** | Click-to-Chat Standard | Client-side 1-click message dispatch via standard web protocol. |
| **Geospatial Mapping** | **Leaflet.js** | `1.9.4` | Interactive client-side mapping for customer density visualization. |
| **Data Visualization** | **Chart.js** | Latest | Canvas-rendered charts for operational and financial dashboards. |
| **Mobile Client** | **Android / Kotlin** | Android 8.0+ (API 26+) | Hardware-accelerated WebView shell with OTA version checking. |

---

## 5. System Architecture

### 5.1 High-Level Architecture

The system organizes responsibilities across client access, application logic, database persistence, and external service integrations:

```mermaid
flowchart TD
    subgraph Clients ["Client Layer"]
        WebClient["Web Browsers\n(Customers & Store Staff)"]
        MobileApp["Companion Mobile Application\n(Store Operations)"]
    end

    subgraph AppServer ["Application Layer"]
        CoreApp["Rental Management Application\n(Catalogues, Bookings, Billing & Analytics)"]
    end

    subgraph DataLayer ["Database Layer"]
        Database[("Database\n(Document Persistence)")]
    end

    subgraph Integrations ["External Integrations"]
        Messaging["Customer Messaging\n(Direct WhatsApp Links)"]
        ExternalServices["External Reporting Services"]
    end

    Clients -->|HTTPS| CoreApp
    CoreApp <-->|Queries & Persistence| Database
    CoreApp -->|Digital Invoices| Messaging
    CoreApp -.->|Aggregated Metrics| ExternalServices
```

### 5.2 Request Lifecycle

Incoming requests pass through a structured lifecycle before responses are returned to users:

```mermaid
flowchart LR
    Req["User Request"] --> Val["Request Validation and Access Checks"]
    Val --> Biz["Business Processing"]
    Biz --> DB["Database Interaction\n(when needed)"]
    DB --> Res["Response"]
    Biz -.->|Cached / Direct| Res
```

---

## 6. Core Business Workflows

### 6.1 Booking Workflow

Processes rental reservations through a clear business-level sequence:

```mermaid
flowchart LR
    Val["Validate Details"] --> Avail["Check Availability"]
    Avail --> Confirm["Confirm Booking"]
    Confirm --> Records["Update Records"]
```

### 6.2 Availability Workflow

Evaluates garment availability across requested dates:

```mermaid
flowchart LR
    Inq["Receive Inquiry"] --> Check["Check Item and Dates"]
    Check --> Res["Return Result"]
```

### 6.3 Payment Workflow

Tracks rental transactions and maintains customer account balances:

```mermaid
flowchart LR
    Tx["Receive Transaction"] --> Val["Validate Amount"]
    Val --> Bal["Update Balance"]
    Bal --> Conf["Confirm Result"]
```

### 6.4 Invoice Workflow

Generates customer invoices with digital payment options and enables direct sharing:

```mermaid
flowchart LR
    Gen["Generate Invoice"] --> Share["Display or Share with Customer"]
```

> [!NOTE]
> **Customer Communication:**  
> Staff can open pre-formatted billing summaries and invoice links directly through standard messaging protocols on desktop or mobile devices, facilitating direct customer communication.

### 6.5 Customer Locality Mapping

Normalizes customer addresses to visualize geographic customer distribution:

```mermaid
flowchart LR
    Addr["Customer Address"] --> Loc["Identify Locality"]
    Loc --> Map["Display on Density Map"]
```

---

## 7. Database Design & Data Strategy

### 7.1 Seasonal Cycle Partitioning

Image Traditional implements a **seasonal collection partitioning pattern**:

- **Why Partition Bookings?** Festival and school seasons generate hundreds of high-frequency booking writes during distinct operational windows. Separating each season into its own physical partition (e.g., separating peak Navaratri festival cycles and Fancy dress academic years) isolates seasonal booking queries between fiscal years, makes legacy seasons read-only upon closure, and simplifies historical archiving.
- **Why Unify Customers?** Partitioning bookings isolated customer records across cycles. To resolve this, Image Traditional implements an automated customer profile synchronization process that combines all historical profiles into centralized master customer directories.

### 7.2 Conceptual Data Model

The following diagram illustrates the primary entities and logical relationships across the system:

```mermaid
erDiagram
    CUSTOMERS ||--o{ BOOKINGS : "place"
    CUSTOMERS ||--o{ TRANSACTION_RECORDS : "associated_with"
    INVENTORY ||--o{ BOOKINGS : "reserved_in"
    SEASONAL_OPERATIONS ||--o{ BOOKINGS : "partitions"
    BOOKINGS ||--o{ TRANSACTION_RECORDS : "generates"
```

---

## 8. Repository Structure

```
Image_Traditional/
├── .env.example                     # Environment configuration template
├── main.py                          # Application entry point and server initialization
├── Procfile                         # Production web server process definition
├── render.yaml                      # Cloud deployment specification
├── requirements.txt                 # Application dependencies
├── runtime.txt                      # Python runtime version
├── android/                         # Companion native Android application
│   ├── app/                         # Android application source code and resources
│   └── build.gradle.kts             # Build configuration
├── scratch/                         # Automated test scripts and verification utilities
└── website/                         # Core web application
    ├── templates/                   # Server-rendered HTML templates
    │   ├── general/                 # Public catalogues and landing views
    │   ├── navaratri/               # Festival rental management and billing views
    │   └── fancy/                   # Fancy dress management and analytics views
    ├── static/                      # Static assets (CSS stylesheets, JavaScript, icons)
    ├── general/                     # Catalogue views, database connectivity, utility helpers
    ├── navaratri/                   # Festival rental booking, calendar, and billing services
    └── fancy/                       # Fancy dress rental operations, BI analytics, and reporting
```

---

## 9. Installation & Local Setup

### 9.1 Prerequisites

- **Python:** `3.11` installed (`python --version`).
- **MongoDB:** Accessible MongoDB Atlas cluster URI or local MongoDB instance (v6.0+).
- **Git:** Installed on local machine.

### 9.2 Step-by-Step Setup

1. **Clone the Repository:**
   ```bash
   git clone https://github.com/SpMandali108/Image_Traditional.git
   cd Image_Traditional
   ```

2. **Create and Activate a Virtual Environment:**
   ```bash
   # Linux / macOS
   python3 -m venv venv
   source venv/bin/activate

   # Windows (PowerShell)
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   ```

3. **Install Dependencies:**
   ```bash
   pip install --upgrade pip
   pip install -r requirements.txt
   ```

### 9.3 Safe Environment Configuration

Create a `.env` file in the project root based on `.env.example`:

```ini
# Application Environment Mode ('production' or 'testing')
APP_ENV=testing

# Database Isolation Configuration
MONGO_DB_PRODUCTION=Image_Traditional
MONGO_DB_TESTING=Image_Traditional_Test

# MongoDB Connection URI (Atlas cluster or local instance)
MONGO_URI=mongodb+srv://your_username:your_password@your_cluster.mongodb.net/?retryWrites=true&w=majority

# Flask Secret Key for Session Signing
key=your_development_secret_key_here

# Administrator Credentials for Local Operations
ADMIN_ID=your_admin_username
ADMIN_PASS=your_admin_password

# Server Port
PORT=5000
```

### 9.4 Start the Application

```bash
python main.py
```

The application will start on `http://127.0.0.1:5000`.

> [!IMPORTANT]
> **Production Deployment Secret Governance:**  
> In production environments (such as Render), never commit secrets or credentials to source control. Configure all required environment variables securely through the hosting provider's Environment Variables / Secret Management dashboard.

---

## 10. Security Architecture & Governance

### Security Design Principles

The application incorporates defense-in-depth principles across data storage, access management, and request handling:

1. **Environment & Data Isolation:**  
   The platform separates production business data from development and testing data using distinct physical databases. Startup verification ensures the application will not initialize without an explicit, valid environment specification.

2. **Access Control & Fail-Closed Authentication:**  
   Administrative operations require authenticated sessions. Authentication mechanisms fail closed—if administrative credentials are not configured or are unavailable, administrative access is denied by default.

3. **Input Sanitization & Safe Parameter Handling:**  
   User inputs across public and administrative interfaces are sanitized and validated against expected data types before processing to prevent query injection and malformed parameter errors.

4. **Session Protection & Standard Transport Security:**  
   Standard HTTP security headers and secure session cookie attributes protect authenticated sessions against cross-site scripting and framing risks.

5. **Abuse Mitigation & Request Throttling:**  
   Public inquiry endpoints are throttled to mitigate repetitive automated requests and scraping.

6. **Customer Data Privacy:**  
   Customer contact information and physical addresses are strictly excluded from automated reporting summaries and external processing.

### Architectural Limitations & Known Trade-Offs

To maintain transparency, the following design boundaries and planned enhancements are documented:

- **Single-Instance Concurrency Scope:** In-process concurrency locking coordinates simultaneous bookings within a single server instance. Distributed deployments across multiple independent worker instances will require shared state coordination or database-level conditional transactions.
- **Form Submission Verification:** State-changing requests currently depend on standard browser session controls and origin checks rather than per-form anti-forgery tokens across all forms.
- **Single-Tenant Administrative Access:** The system currently relies on single-tenant administrative credentials. A multi-user directory with individual staff accounts, role-based access control, and salted password storage is part of the future development roadmap.

---

## 11. Verified Test Suites & Quality Assurance

The project includes test and verification suites to validate critical system behaviors. Execution of these suites confirms the following verified results:

| Test Suite | Scope | Verified Result | Key Behaviors Verified |
| :--- | :--- | :---: | :--- |
| **Security & Authentication Review** | Security & Auth | **8/8 PASSED** | Unauthenticated session redirects, credential non-exposure, invalid authentication rejection, customer data protection. |
| **Native Android APK & Web Protection** | APK & Web Protection | **9/9 PASSED** | Protected launcher views, public pages clean of APK download exposure, authenticated staff access, verified release archive. |
| **Web Architecture Decoupling** | Web Architecture | **7/7 PASSED** | Proper retirement of deprecated service worker components, clean client-side asset delivery. |
| **App & Web UI Synchronization** | UI & Synchronization | **7/7 PASSED** | Synchronized stylesheets, verified responsive viewports across mobile and desktop navigation. |
| **Database Isolation & Startup Fail-Safe** | Startup Safety | **PASSED** | Application safely halts startup when environment configuration is missing or invalid, preventing accidental database cross-contamination. |

---

## 12. Future Engineering Roadmap

The following technical enhancements represent planned improvements aligned with system evolution:

1. **Form-Level CSRF Protection:**
   - Integrate form-level CSRF token generation and validation across state-changing HTML forms.
2. **Distributed Locking for Horizontal Scaling:**
   - Replace in-process locking with atomic database conditional updates or Redis-based distributed locking to support multi-worker deployments.
3. **Database-Backed Multi-User Authentication:**
   - Introduce an administrative users collection with salted password hashing (e.g. `bcrypt` or `argon2id`) and role-based access control (e.g., Cashier vs. Manager).
4. **Automated Continuous Offsite Backups:**
   - Implement continuous automated replication to secure cloud object storage.
5. **Continuous Integration (CI) Workflows:**
   - Configure GitHub Actions to automatically execute automated test suites on pull requests.

---

## 13. License & Attribution

- **Proprietary Notice:** Image Traditional is proprietary software engineered for Image Traditional, Ahmedabad, Gujarat, India.
- **Copyright:** © 2024–2026 Image Traditional. All rights reserved.
- **Confidentiality:** Source code, business logic, customer database schemas, and architectural designs are proprietary assets. Unauthorized copying, distribution, or commercial reuse is strictly prohibited.
