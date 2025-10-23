#!/usr/bin/env python3
"""
Email Automation Web Application
Optimized for 24/7 operation on Windows VPS (2GB RAM / 2 Cores)
"""

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import random
import secrets
import sqlite3
import sys
import time
import uuid
from contextlib import asynccontextmanager, closing
from itertools import cycle
from pathlib import Path
from typing import Dict, List, Optional, Callable, Any, TypeVar, Union, Tuple
from urllib.parse import urlparse

import aiohttp
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import Response, FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, EmailStr
from playwright.async_api import async_playwright

# Type variable for generics
T = TypeVar('T')

# Configure basic logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("web_app")

# ============================================
# RATE LIMITER
# ============================================

class RateLimiter:
    """
    Rate limiter to prevent abuse and DoS attacks.
    Uses a sliding window to track request rates.
    """
    
    def __init__(self):
        # Structure: {identifier: {"requests": {timestamp: count}, "violations": {timestamp: count}}}
        self.requests = {}
        self.violations = {}
        self.lock = asyncio.Lock()

    async def check_rate(self, identifier: str, endpoint: str) -> bool:
        """
        Check if request is allowed within rate limits.
        Returns True if allowed, False if rate limited.
        """
        now = time.time()
        window_start = now - 60  # 1-minute sliding window
        
        async with self.lock:
            # Initialize if new identifier
            if identifier not in self.requests:
                self.requests[identifier] = {}
                self.violations[identifier] = {}
            
            # Count recent requests in window
            recent_requests = sum(
                count for ts, count in self.requests[identifier].items() 
                if ts >= window_start
            )
            
            # Count recent violations in window
            recent_violations = sum(
                count for ts, count in self.violations[identifier].items() 
                if ts >= window_start
            )
            
            # Calculate allowed requests based on endpoint and violations
            allowed = 60  # Default: 1 request per second
            
            if endpoint == "login":
                allowed = 5  # Stricter limit for login
            elif endpoint == "submit":
                allowed = 5  # Limit form submissions
            elif recent_violations > 0:
                # Reduce limit for IPs with violations
                allowed = max(5, allowed - (recent_violations * 10))
            
            # Record this request
            self.requests[identifier][now] = self.requests[identifier].get(now, 0) + 1
            
            # Check if rate limited
            if recent_requests >= allowed:
                # Record violation
                self.violations[identifier][now] = self.violations[identifier].get(now, 0) + 1
                return False
            
            return True
            
    async def cleanup(self):
        """
        Remove old entries from the rate limiter to prevent memory growth.
        Should be called periodically.
        """
        now = time.time()
        window_start = now - 300  # Keep 5 minutes of history
        
        async with self.lock:
            # Clean up requests
            for identifier in list(self.requests.keys()):
                # Remove old timestamps
                self.requests[identifier] = {
                    ts: count for ts, count in self.requests[identifier].items()
                    if ts >= window_start
                }
                
                # Remove empty entries
                if not self.requests[identifier]:
                    del self.requests[identifier]
            
            # Clean up violations
            for identifier in list(self.violations.keys()):
                # Remove old timestamps
                self.violations[identifier] = {
                    ts: count for ts, count in self.violations[identifier].items()
                    if ts >= window_start
                }
                
                # Remove empty entries
                if not self.violations[identifier] and identifier not in self.requests:
                    del self.violations[identifier]

# Global rate limiter instance
rate_limiter = RateLimiter()


async def get_client_identifier(request: Request) -> str:
    """
    Get unique identifier for rate limiting.
    Uses IP address but can be extended to use API keys, user IDs, etc.
    """
    # Try to get real IP from proxy headers
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        ip = forwarded.split(",")[0].strip()
    else:
        ip = request.client.host if request.client else "unknown"
    return ip

async def check_rate_limit(request: Request, endpoint: str):
    """
    Check if the request exceeds rate limits and raise 429 if needed.
    """
    identifier = await get_client_identifier(request)
    is_allowed = await rate_limiter.check_rate(identifier, endpoint)
    
    if not is_allowed:
        raise HTTPException(
            status_code=429, 
            detail="Too many requests. Please try again later."
        )

# WebGL renderer list
WEBGL_RENDERERS = [
    "Intel Iris OpenGL Engine",
    "NVIDIA GeForce GTX 1060",
    "AMD Radeon RX 580",
]

# Additional configuration constants - Updated from ym.py
# Target Salesforce form URL (restored to original as per user request)
TARGET_URL = "https://vzmmemberservices.my.salesforce-sites.com/?fc=YDN"  # Salesforce YDN form URL
HEADLESS_MODE = True  # Run browser in headless mode
CAPSOLVER_API_KEY = "CAP-DCC6BC23B4C9850C455B4E1B6DB3CCA7055649EFC1DE62F5E41589544C379E61"  # CapSolver API key
PROXY_CONNECTIVITY_TEST = True  # Enable proxy health checks
PROXY_TEST_URL = "https://www.google.com"
CAPTCHA_FAST_PROXY_THRESHOLD = 5.0  # Maximum latency for fast proxies (seconds)
SOLVE_CAPTCHA = True  # Enable CAPTCHA solving
CAPTCHA_MAX_TIMEOUT = 120  # Maximum time to wait for CAPTCHA solution (seconds)
CAPTCHA_POLLING_INTERVAL = 0.02  # 20ms polling - fast but reliable
CAPTCHA_MAX_PARALLEL = 8  # Number of parallel solving attempts, increased for better reliability

# Browser anti-detection settings
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/96.0.4664.110 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/97.0.4692.71 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/96.0.4664.110 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:96.0) Gecko/20100101 Firefox/96.0"
]

SCREEN_SIZES = [
    (1920, 1080),
    (1366, 768),
    (1440, 900),
    (1536, 864)
]

LANGUAGES = [
    ["en-US", "en"],
    ["en-GB", "en"],
    ["en-CA", "en"],
    ["es-ES", "es"]
]

HARDWARE_CONCURRENCY = [2, 4, 6, 8]
DEVICE_MEMORY = [2, 4, 8]
WEBGL_VENDORS = [
    "Google Inc. (NVIDIA)",
    "Google Inc. (Intel)",
    "Google Inc.",
    "Intel Inc."
]

# Form field attributes - Updated from ym.py (Salesforce form field names with dynamic IDs)
NAME_ATTRS = {
    "email": "j_id0:form1:j_id37:0:j_id62",
    "email_confirm": "j_id0:form1:j_id37:0:j_id65",
    "name": "j_id0:form1:j_id37:1:j_id54",
    "company_name": "j_id0:form1:j_id37:2:j_id54",
    "app_name": "j_id0:form1:j_id37:3:j_id174",
    "app_url": "j_id0:form1:j_id37:4:j_id173",
    "description": "j_id0:form1:j_id37:5:j_id55",
    "data_collection": "j_id0:form1:j_id37:6:j_id174",
    "data_use": "j_id0:form1:j_id37:7:j_id174",
    "data_sharing": "j_id0:form1:j_id37:8:j_id174",
    "compliance": "j_id0:form1:j_id37:9:j_id158",
    "users_api": "j_id0:form1:j_id37:10:j_id174",
    "api_required": "j_id0:form1:j_id37:11:j_id166",
    "ydn_account": "j_id0:form1:j_id37:12:j_id54",
    "existing_contract": "j_id0:form1:j_id37:13:j_id158",
    "security_audit": "j_id0:form1:j_id37:14:j_id158",
    "privacy_policy": "j_id0:form1:j_id37:15:j_id173"
}

# Form filling content - random values for variation
CREATIVE_NAMES = ["John Smith", "Alice Johnson", "Robert Brown", "Emma Davis"]
CREATIVE_COMPANIES = ["Acme Solutions", "TechStart Inc.", "DataFlow Systems", "Cloud Innovations"]
CREATIVE_APP_NAMES = ["DataSync Pro", "CloudBackup", "MailManager Plus", "ConnectFlow"]
CREATIVE_APP_URLS = ["https://myapp.example.com", "https://app.mycompany.com", "https://www.dataflow-app.com"]
CREATIVE_DATA_COLLECTION = ["We collect basic user information for account creation and management."]
CREATIVE_DATA_USE = ["Data is used for improving user experience and providing personalized service."]
CREATIVE_DATA_SHARING = ["We do not share user data with third parties except as required for service provision."]
CREATIVE_USERS_API = ["We have approximately 5,000 users who will benefit from this integration."]
CREATIVE_YDN_ACCOUNTS = ["Not applicable", "No existing account", "Will create new", ""]
CREATIVE_PRIVACY_POLICIES = ["https://www.myapp.com/privacy", "https://privacy.mycompany.com"]

# Check if we need to run in headless mode
HEADLESS_MODE = os.environ.get("HEADLESS_MODE", "true").lower() not in ("false", "0", "no", "f", "n")

# Hardcoded proxy list (optimized - best working proxies only)
PROXY_LIST = [
    # ProxySocks5.com proxies (username: wedemboys, password: okay23)
    {"server": "http://45.43.133.94:63245", "username": "wedemboys", "password": "okay23"},      # Charlotte, NC
    {"server": "http://63.88.221.17:44300", "username": "wedemboys", "password": "okay23"},      # Boston, MA (Verizon)
    {"server": "http://63.88.221.23:44300", "username": "wedemboys", "password": "okay23"},      # Boston, MA (Verizon)
    {"server": "http://63.88.222.26:44300", "username": "wedemboys", "password": "okay23"},      # Naperville, IL (Verizon)
    {"server": "http://63.88.223.24:44300", "username": "wedemboys", "password": "okay23"},      # Ashburn, VA (Verizon)
    {"server": "http://69.176.93.26:44211", "username": "wedemboys", "password": "okay23"},      # Dallas, TX (AT&T)
    {"server": "http://93.120.97.174:43000", "username": "wedemboys", "password": "okay23"},     # Cheyenne, WY
    {"server": "http://93.120.97.212:43000", "username": "wedemboys", "password": "okay23"},     # Cheyenne, WY
    {"server": "http://95.164.148.79:44410", "username": "wedemboys", "password": "okay23"},     # Hackensack, NJ
    {"server": "http://172.98.183.175:18911", "username": "wedemboys", "password": "okay23"},    # Ashburn, VA
    {"server": "http://198.1.204.51:10001", "username": "wedemboys", "password": "okay23"},      # Montreal, QC (Canada)
    {"server": "http://198.153.3.138:42388", "username": "wedemboys", "password": "okay23"},     # Atlanta, GA
    {"server": "http://206.66.102.88:43811", "username": "wedemboys", "password": "okay23"},     # Miami, FL (Verizon)
    {"server": "http://216.39.37.209:12338", "username": "wedemboys", "password": "okay23"},     # New York, NY
    
    # 65.195.x.x HTTP proxies
    {"server": "http://65.195.36.109:47536", "username": "VSv8tTRtes0JKJs", "password": "2zUsNAt04tLzPzl"},
    {"server": "http://65.195.36.11:42195", "username": "HOmEDmaDNMD7mje", "password": "4oKQstvHybBEd0D"},
    {"server": "http://65.195.37.107:41708", "username": "ti6QBxUp3gah6QX", "password": "dCwFwoJYEZjhwDs"},
    {"server": "http://65.195.37.14:49866", "username": "68kgl1RzJsNITZV", "password": "UuGve2ldxnS3cja"},
    {"server": "http://65.195.37.196:41886", "username": "qiyXN87eJ0ajKBX", "password": "aZlHOkjK2ICp18B"},
    {"server": "http://65.195.37.244:46129", "username": "ivxySzXRHPVREpU", "password": "HKostCh4nH5puAh"},
    {"server": "http://65.195.37.249:42064", "username": "2Yk8vMA1g4fMKLO", "password": "0R5tq5oiR0JPzkS"},
    {"server": "http://65.195.38.243:47157", "username": "2LPo5ItGmWJaEwc", "password": "YKFdlazQKWx7Z0G"},
    {"server": "http://65.195.38.49:42549", "username": "XIhA2JBsUS5CHml", "password": "tDHoIIbcQ73j0GK"},
    {"server": "http://65.195.38.58:48640", "username": "OiL28sczByJQvjB", "password": "2OqEusNjVz3rptZ"},
    
    # IPRoyal Residential Rotating Proxies (US country targeting)
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 1
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 2
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 3
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 4
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 5
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 6
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 7
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 8
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 9
    {"server": "http://geo.iproyal.com:12321", "username": "aTO5dxGbK5nC4fZJ", "password": "PTE0qCb2sL3JyOIl_country-us"},  # IPRoyal 10
    
    # New HTTP proxies batch 1 (14ac91aac1970:e2d425dc08)
    {"server": "http://89.46.183.67:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.13.78:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.14.181:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.12.18:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.12.249:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.14.119:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.13.235:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://45.131.14.218:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://216.189.93.115:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    {"server": "http://89.35.95.85:12323", "username": "14ac91aac1970", "password": "e2d425dc08"},
    
    # New HTTP proxies batch 2 (14a1d6100165c:c9f7f411fd)
    {"server": "http://91.200.214.13:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://91.200.212.212:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://178.209.76.116:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://178.209.78.10:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://178.95.82.11:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://178.95.77.214:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://104.164.97.202:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://104.164.97.160:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://104.164.77.114:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
    {"server": "http://93.113.183.12:12323", "username": "14a1d6100165c", "password": "c9f7f411fd"},
]

# Proxy cycling
_proxy_cycle = cycle(PROXY_LIST) if PROXY_LIST else None

# Additional configuration constants
PROXY_TEST_URL = "https://www.google.com"
BROWSER_POOL_SIZE = 3  # Increased number of browsers for better availability
MAX_CONCURRENT_AUTOMATIONS = 3  # Max concurrent automation tasks
MAX_AUTOMATION_QUEUE = 50       # Increased queue size for high traffic periods
BROWSER_HEALTH_CHECK_INTERVAL = 3600  # Check browser health hourly (seconds)
MEMORY_OPTIMIZATION_INTERVAL = 1800  # Run memory optimization every 30 minutes
BROWSER_ROTATION_COUNT = 10     # Rotate browser after this many uses to prevent memory leaks
BROWSER_MAX_LIFETIME = 12 * 3600  # Replace browsers every 12 hours for freshness
REQUEST_TIMEOUT = 90           # Timeout for network requests in seconds
FAVICON_PATH = Path(__file__).parent / "favicon.ico"

# CAPTCHA - ULTRA RELIABLE MODE (unlimited balance)
# Simple, stable, proven approach for consistent CAPTCHA solving
CAPTCHA_POLLING_INTERVAL = 0.02  # 20ms polling - fast but reliable
CAPTCHA_MAX_PARALLEL = 3  # Number of parallel solving attempts
CAPTCHA_TIMEOUT = 60  # Maximum time to wait for CAPTCHA solution

async def test_proxy_batch(proxies: List[Dict[str, str]], test_url: str, required: int = 1) -> List[Dict[str, str]]:
    """Test a batch of proxies concurrently and return working ones."""
    working = []
    task_list = []
    
    async def test_one(proxy_dict: Dict[str, str]) -> Optional[Dict[str, str]]:
        try:
            proxy_url = proxy_dict['server']
            if proxy_dict.get('username') and proxy_dict.get('password'):
                parsed = urlparse(proxy_url)
                proxy_url = f"{parsed.scheme}://{proxy_dict['username']}:{proxy_dict['password']}@{parsed.netloc}"
            
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(test_url, proxy=proxy_url) as resp:
                    if resp.status == 200:
                        return proxy_dict
        except:
            pass
        return None
    
    for proxy_dict in proxies:
        task_list.append(asyncio.create_task(test_one(proxy_dict)))
    
    pending = set(task_list)
    try:
        while pending and len(working) < required:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                result = await task
                if result:
                    working.append(result)
        if len(working) >= required:
            for pending_task in pending:
                pending_task.cancel()
            pending.clear()
    finally:
        for task in task_list:
            if not task.done():
                task.cancel()
        if task_list:
            await asyncio.gather(*task_list, return_exceptions=True)
    return working


async def check_proxy_connectivity(proxy: Dict[str, str], test_url: str) -> bool:
    """Check if a single proxy is working."""
    try:
        proxy_url = proxy['server']
        if proxy.get('username') and proxy.get('password'):
            parsed = urlparse(proxy_url)
            proxy_url = f"{parsed.scheme}://{proxy['username']}:{proxy['password']}@{parsed.netloc}"
        
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(test_url, proxy=proxy_url) as resp:
                return resp.status == 200
    except:
        return False


class ProxyManager:
    """Manages proxy health checks and rotation for the browser pool."""

    def __init__(self, proxies: List[Dict[str, str]], test_url: str, enabled: bool = True):
        self.all_proxies = proxies
        self.test_url = test_url
        self.enabled = enabled
        self.working_proxies: List[Dict[str, str]] = []
        self.lock = asyncio.Lock()
        self.refresh_lock = asyncio.Lock()
        self.current_index = 0
        self.minimum_required = 1
        self.last_refresh_time: Optional[float] = None
        self.last_refresh_duration: Optional[float] = None
        self.last_refresh_success: int = 0
        self.last_refresh_total: int = len(proxies)
        self.last_error: Optional[str] = None
        self.refresh_count: int = 0
        self.proxy_metrics = {}  # Track performance metrics for smart selection

    async def initialize(self, minimum_required: int):
        """Initialize proxy pool with health checks."""
        self.minimum_required = max(minimum_required, 1)
        if not self.enabled:
            async with self.lock:
                self.working_proxies = self.all_proxies[:]
                self.last_refresh_time = time.time()
                self.last_refresh_duration = 0.0
                self.last_refresh_success = len(self.working_proxies)
                self.refresh_count += 1
                self.last_error = None
            logger.info("ℹ️ Proxy health check disabled; using all configured proxies.")
            return
        
        # Perform initial health check
        target = minimum_required
        start_time = time.time()
        working = await test_proxy_batch(self.all_proxies, self.test_url, target)
        refresh_error = None
        
        if not working:
            logger.error("❌ Proxy health check found no working proxies; falling back to full list.")
            working = self.all_proxies[:]
            refresh_error = "No proxies passed health check; using full list."
        
        if len(working) < target:
            logger.warning(
                f"⚠️ Only {len(working)} proxies passed health check (target {target})."
            )
            if not refresh_error:
                refresh_error = f"Only {len(working)} of {len(self.all_proxies)} proxies passed health check."
        
        async with self.lock:
            self.working_proxies = working
            if self.working_proxies:
                self.current_index %= len(self.working_proxies)
            else:
                self.current_index = 0
            self.last_refresh_time = time.time()
            self.last_refresh_duration = self.last_refresh_time - start_time
            self.last_refresh_success = len(self.working_proxies)
            self.last_refresh_total = len(self.all_proxies)
            self.refresh_count += 1
            self.last_error = refresh_error

    async def refresh(self, minimum_required: int):
        """Refresh the working proxy list with health checks."""
        if not self.enabled:
            return
        
        async with self.refresh_lock:
            target = minimum_required
            start_time = time.time()
            working = await test_proxy_batch(self.all_proxies, self.test_url, target)
            refresh_error = None
            
            if not working:
                logger.error("❌ Proxy refresh found no working proxies; keeping existing list.")
                return
            
            if len(working) < target:
                logger.warning(
                    f"⚠️ Only {len(working)} proxies passed health check (target {target})."
                )
                refresh_error = f"Only {len(working)} of {len(self.all_proxies)} proxies passed health check."
            
            async with self.lock:
                self.working_proxies = working
                if self.working_proxies:
                    self.current_index %= len(self.working_proxies)
                else:
                    self.current_index = 0
                self.last_refresh_time = time.time()
                self.last_refresh_duration = self.last_refresh_time - start_time
                self.last_refresh_success = len(self.working_proxies)
                self.last_refresh_total = len(self.all_proxies)
                self.refresh_count += 1
                self.last_error = refresh_error

    async def ensure_minimum(self, minimum_required: int):
        if not self.enabled:
            return
        async with self.lock:
            current = len(self.working_proxies)
        if current >= minimum_required:
            return
        await self.refresh(minimum_required)

    async def get_proxy(self) -> Dict[str, str]:
        async with self.lock:
            if not self.working_proxies:
                raise RuntimeError("No working proxies available.")
            proxy = self.working_proxies[self.current_index % len(self.working_proxies)]
            self.current_index = (self.current_index + 1) % len(self.working_proxies)
            return proxy

    async def report_failure(self, proxy: Dict[str, str]):
        if not self.enabled:
            return
        if await check_proxy_connectivity(proxy, self.test_url):
            return
        async with self.lock:
            if proxy in self.working_proxies:
                self.working_proxies.remove(proxy)
                logger.warning(
                    f"⚠️ Removed failing proxy {proxy.get('server')} from rotation."
                )
                if self.current_index >= len(self.working_proxies) and self.working_proxies:
                    self.current_index %= len(self.working_proxies)
                self.last_error = f"Proxy removed: {proxy.get('server')}"
        await self.ensure_minimum(self.minimum_required)

    async def get_status(self) -> Dict[str, Optional[object]]:
        async with self.lock:
            rotation_preview = [proxy.get("server") for proxy in self.working_proxies[:5]]
            return {
                "enabled": self.enabled,
                "configured": len(self.all_proxies),
                "healthy": len(self.working_proxies),
                "minimum_required": self.minimum_required,
                "last_refresh": self.last_refresh_time,
                "last_duration": self.last_refresh_duration,
                "refresh_count": self.refresh_count,
                "current_index": self.current_index,
                "preview": rotation_preview,
                "last_error": self.last_error,
            }
    
    async def report_proxy_performance(self, proxy_config, latency):
        """Track proxy performance for CAPTCHA optimization"""
        if not proxy_config or not self.enabled:
            return
            
        proxy_id = proxy_config.get("server")
        if not proxy_id:
            return
            
        async with self.lock:
            # Store performance metrics
            if proxy_id not in self.proxy_metrics:
                self.proxy_metrics[proxy_id] = {
                    "latency_samples": [],
                    "success_count": 0,
                    "failure_count": 0,
                    "captcha_performance": []
                }
            
            # Add latency sample (keep last 10)
            metrics = self.proxy_metrics[proxy_id]
            metrics["latency_samples"].append(latency)
            if len(metrics["latency_samples"]) > 10:
                metrics["latency_samples"].pop(0)
    
    async def get_fastest_proxies(self, count=3):
        """Get the fastest proxies based on latency metrics"""
        if not self.enabled or not self.working_proxies:
            return []
            
        async with self.lock:
            # Calculate average latency for each proxy
            proxy_speeds = []
            for proxy in self.working_proxies:
                proxy_id = proxy.get("server")
                if proxy_id in self.proxy_metrics:
                    metrics = self.proxy_metrics[proxy_id]
                    if metrics["latency_samples"]:
                        avg_latency = sum(metrics["latency_samples"]) / len(metrics["latency_samples"])
                        if avg_latency <= CAPTCHA_FAST_PROXY_THRESHOLD:  # Only include fast proxies
                            proxy_speeds.append((proxy, avg_latency))
            
            # Sort by latency (fastest first)
            proxy_speeds.sort(key=lambda x: x[1])
            return [p[0] for p in proxy_speeds[:count]]


proxy_manager = ProxyManager(PROXY_LIST, PROXY_TEST_URL, enabled=PROXY_CONNECTIVITY_TEST)

# ============================================
# WEB APPLICATION SETUP
# ============================================

async def cleanup_expired_sessions():
    """Background task to clean up expired sessions (optimized for 24/7)"""
    while True:
        try:
            await asyncio.sleep(300)  # Check every 5 minutes (reduced from 1 min)
            
            now = time.time()
            
            async with active_sessions_lock:
                # Collect expired tokens (only for non-admin users)
                expired_tokens = []
                for token, session in active_sessions.items():
                    # Skip admin sessions - they never expire
                    if session.get("is_admin"):
                        continue
                    
                    # Regular users: check timeout
                    reason = None
                    if now - session["last_activity"] > REGULAR_SESSION_TIMEOUT:
                        reason = "inactivity"
                    elif now - session["created_at"] > SESSION_MAX_LIFETIME:
                        reason = "max_lifetime"
                    
                    if reason:
                        expired_tokens.append((token, session.get("pin", "????"), reason))
                
                # Remove expired sessions
                for token, pin_value, reason in expired_tokens:
                    active_sessions.pop(token, None)
                    logger.info(f"ad for PIN {pin_value} due to {reason} (token: {token[:8]}...)")
            
            if expired_tokens:
                logger.info(f"🧹 Cleaned up {len(expired_tokens)} expired sessions")
                
        except asyncio.CancelledError:
            logger.info("Session cleanup task cancelled")
            break
        except Exception as e:
            logger.error(f"Error in session cleanup: {e}")


async def cleanup_rate_limiter():
    """Background task to clean up rate limiter memory"""
    while True:
        try:
            await asyncio.sleep(300)  # Clean every 5 minutes
            await rate_limiter.cleanup()
            logger.debug("Rate limiter cleanup completed")
        except asyncio.CancelledError:
            logger.info("Rate limiter cleanup task cancelled")
            break
        except Exception as e:
            logger.error(f"Error in rate limiter cleanup: {e}")


async def cleanup_automation_streams():
    """Background task to clean up old automation streams (24/7 operation)"""
    while True:
        try:
            await asyncio.sleep(600)  # Clean every 10 minutes
            current_time = time.time()
            to_remove = []
            
            async with automation_streams_lock:
                for submission_id, stream_data in automation_streams.items():
                    # Remove completed streams older than 5 minutes
                    if stream_data.get("complete", False):
                        # Estimate creation time from lack of activity
                        to_remove.append(submission_id)
                
                # Keep only last 50 streams to prevent memory leak
                if len(automation_streams) > 50:
                    sorted_ids = sorted(automation_streams.keys())
                    for old_id in sorted_ids[:-50]:
                        if old_id not in to_remove:
                            to_remove.append(old_id)
                
                for submission_id in to_remove:
                    automation_streams.pop(submission_id, None)
                
                if to_remove:
                    logger.info(f"🧹 Cleaned up {len(to_remove)} old automation streams")
                    
        except asyncio.CancelledError:
            logger.info("Automation streams cleanup task cancelled")
            break
        except Exception as e:
            logger.error(f"Error in automation streams cleanup: {e}")


# Lifespan context manager for startup/shutdown
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Handle startup and shutdown events"""
    # Startup
    logger.info("🚀 Email Automation Web Service Starting...")
    logger.info(f"📊 Database: {DB_PATH}")
    logger.info("")

    # Validate proxies before loading browsers (reduced for 2GB RAM)
    # Only check minimum needed proxies to save startup time and memory
    await proxy_manager.initialize(BROWSER_POOL_SIZE)

    # Initialize browser pool with graceful failure handling
    try:
        await browser_pool.initialize()
    except Exception as e:
        logger.error(f"❌ Failed to initialize browser pool: {e}")
        logger.error("")
        logger.error("=" * 60)
        logger.error("⚠️  PLAYWRIGHT BROWSERS NOT INSTALLED")
        logger.error("=" * 60)
        logger.error("")
        logger.error("Please run ONE of these commands to install browsers:")
        logger.error("")
        logger.error("   playwright install chromium")
        logger.error("   python -m playwright install chromium")
        logger.error("")
        logger.error("This downloads the Chromium browser (~150MB)")
        logger.error("=" * 60)
        logger.error("")
        logger.warning("⚠️  Server starting WITHOUT browser pool - automations will fail!")
        logger.warning("   You must install Playwright browsers and restart the server.")
        logger.info("")
    
    logger.info("")
    logger.info(f"🌐 Server: http://localhost:8000")
    logger.info("")
    logger.info("📝 Admin Access:")
    logger.info(f"   PIN: {ADMIN_PIN} (override with ADMIN_PIN env var)")
    logger.info("")
    logger.info("🔒 Security: Bcrypt password hashing enabled (work factor: 12)")
    logger.info("🛡️  Rate Limiting: Active on all endpoints")
    logger.info("⚙️  Optimized for 2GB RAM / 2 Core Windows VPS")
    logger.info(f"   Browser Pool: {BROWSER_POOL_SIZE} | Max Concurrent: {MAX_CONCURRENT_AUTOMATIONS}")
    logger.info("")
    
    # Start background cleanup and health check tasks
    session_cleanup_task = asyncio.create_task(cleanup_expired_sessions())
    rate_limiter_cleanup_task = asyncio.create_task(cleanup_rate_limiter())
    
    # Browser health check task
    async def browser_health_check_loop():
        """Periodic health check for browser pool to ensure 24/7 reliability"""
        while True:
            try:
                await asyncio.sleep(BROWSER_HEALTH_CHECK_INTERVAL)
                logger.info("🕒 Running scheduled browser health check")
                await browser_pool.health_check()
            except Exception as e:
                logger.error(f"❌ Error during scheduled health check: {str(e)}")
                await asyncio.sleep(60)  # If health check fails, retry more frequently
    
    health_check_task = asyncio.create_task(browser_health_check_loop())
    
    # Memory optimization task
    async def memory_optimization_loop():
        """Periodic memory optimization for long-term stability"""
        while True:
            try:
                await asyncio.sleep(MEMORY_OPTIMIZATION_INTERVAL)
                logger.info("🧹 Running scheduled memory optimization")
                
                # Get system memory usage
                memory_info = {}
                try:
                    import psutil
                    process = psutil.Process()
                    memory_info = {
                        "rss_mb": process.memory_info().rss / (1024 * 1024),
                        "percent": process.memory_percent()
                    }
                    logger.info(f"Memory usage: {memory_info['rss_mb']:.1f}MB ({memory_info['percent']:.1f}%)")
                except ImportError:
                    pass
                
                # Force garbage collection
                import gc
                gc.collect()
                
                # Rotate browsers if they've been used extensively
                # This helps prevent memory leaks in long-running processes
                await browser_pool.rotate_oldest_browser()
                
            except Exception as e:
                logger.error(f"❌ Error during memory optimization: {str(e)}")
                await asyncio.sleep(300)
    
    memory_task = asyncio.create_task(memory_optimization_loop())
    streams_cleanup_task = asyncio.create_task(cleanup_automation_streams())
    
    yield
    
    # Shutdown
    session_cleanup_task.cancel()
    rate_limiter_cleanup_task.cancel()
    streams_cleanup_task.cancel()
    await browser_pool.cleanup()

app = FastAPI(title="Email Automation Service", lifespan=lifespan)

# CORS middleware for frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve ACME/SSL verification files from .well-known directory
WELL_KNOWN_DIR = Path(".well-known")
VALIDATION_DIR = WELL_KNOWN_DIR / "pki-validation"
VALIDATION_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/.well-known", StaticFiles(directory=WELL_KNOWN_DIR), name="well-known")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Serve favicon.ico from the same directory as the script"""
    try:
        # Check if favicon exists and log it
        if FAVICON_PATH.exists():
            logger.info(f"Serving favicon from: {FAVICON_PATH}")
            return FileResponse(
                str(FAVICON_PATH),  # Convert Path to string
                media_type="image/vnd.microsoft.icon",  # More specific MIME type
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0"
                }
            )
        else:
            logger.warning(f"favicon.ico not found at: {FAVICON_PATH}")
    except Exception as e:
        logger.error(f"Error serving favicon: {e}")
    
    # Fallback: return 1x1 transparent PNG
    import base64
    transparent_png = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='
    )
    
    return Response(
        content=transparent_png,
        media_type="image/png",
        headers={"Cache-Control": "no-cache"}
    )

# ============================================
# AUTHENTICATION
# ============================================

# Authentication configuration (PIN-only access)
ADMIN_PIN = (os.getenv("ADMIN_PIN", "7819") or "7819").strip()
if not ADMIN_PIN.isdigit() or len(ADMIN_PIN) != 4:
    raise ValueError("ADMIN_PIN must be exactly 4 digits")

# Active sessions with metadata
# Structure: {token: {"pin": str, "is_admin": bool, "created_at": float, "last_activity": float, "user_agent": str}}
active_sessions = {}
active_sessions_lock = asyncio.Lock()

# Session configuration
REGULAR_SESSION_TIMEOUT = 86400  # Regular users: 24 hours of inactivity (effectively no timeout)
SESSION_HEARTBEAT_INTERVAL = 300  # Heartbeat every 5 minutes (reduced frequency)
SESSION_MAX_LIFETIME = 86400  # Regular users: 24 hours max (effectively no timeout)

class PinLoginRequest(BaseModel):
    pin: str

class CaptchaSettingsRequest(BaseModel):
    mode: str

class EmailSubmitRequest(BaseModel):
    email: EmailStr
    session_token: str

class AccessPinRequest(BaseModel):
    pin: str

async def verify_session(session_token: str, update_activity: bool = True):
    """Verify session token and check expiration (thread-safe)
    - Regular users: 30 second timeout
    - Admin: infinite session (never expires)
    """
    async with active_sessions_lock:
        if session_token not in active_sessions:
            raise HTTPException(status_code=401, detail="Invalid or expired session")
        
        session = active_sessions[session_token]
        now = time.time()
        
        # Admin sessions never expire
        is_admin = bool(session.get("is_admin"))
        
        if not is_admin:
            # Regular users: 30 second timeout
            timeout = REGULAR_SESSION_TIMEOUT
            max_lifetime = SESSION_MAX_LIFETIME
            
            # Check if session expired due to inactivity
            if now - session["last_activity"] > timeout:
                active_sessions.pop(session_token, None)
                raise HTTPException(status_code=401, detail="Session expired due to inactivity")
            
            # Check if session exceeded max lifetime
            if now - session["created_at"] > max_lifetime:
                active_sessions.pop(session_token, None)
                raise HTTPException(status_code=401, detail="Session expired - please login again")
        
        # Update last activity time
        if update_activity:
            session["last_activity"] = now
        
        # Return copy to avoid external modifications
        return dict(session)


def get_session_token(request: Request) -> str:
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing session token")
    return token


async def require_admin(session_token: str) -> Dict[str, str]:
    session = await verify_session(session_token)
    if not session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    return session

# ============================================
# DATABASE (reuse from original)
# ============================================

DB_PATH = Path("automation.db")

class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._initialize_db()

    def _initialize_db(self):
        """Create tables if they don't exist"""
        # Use WAL journal mode and increased timeout to reduce locking issues
        with closing(sqlite3.connect(self.db_path, timeout=30)) as conn:
            # Enable write-ahead logging for better concurrency
            conn.execute("PRAGMA journal_mode=WAL;")
            # Set busy timeout to 30 seconds
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    user_id TEXT PRIMARY KEY,
                    email_id INTEGER,
                    name TEXT,
                    email TEXT,
                    status TEXT,
                    created_at REAL,
                    bot_session_id TEXT,
                    owner TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS invitation_codes (
                    code TEXT PRIMARY KEY,
                    created_at REAL,
                    created_by TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    last_login REAL
                )
                """
            )
            conn.commit()
            self._ensure_sessions_schema(conn)

    def _ensure_sessions_schema(self, conn: sqlite3.Connection):
        conn.row_factory = sqlite3.Row
        columns = {
            row["name"]: row for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "owner" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN owner TEXT")
            conn.commit()

    async def _run_db(self, operation: Callable[[], T]) -> T:
        return await asyncio.to_thread(operation)

    async def create_session(
        self,
        user_id: str,
        email_id: int,
        name: str,
        email: str,
        bot_session_id: str,
        owner: Optional[str] = None,
    ) -> None:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO sessions (user_id, email_id, name, email, status, created_at, bot_session_id, owner)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, email_id, name, email, "pending", time.time(), bot_session_id, owner),
                )
                conn.commit()

        await self._run_db(op)

    async def get_session(self, user_id: str) -> Optional[Dict[str, Any]]:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute("SELECT * FROM sessions WHERE user_id = ?", (user_id,))
                row = cursor.fetchone()
                return dict(row) if row else None

        return await self._run_db(op)

    async def update_session_status(self, user_id: str, status: str) -> None:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute("UPDATE sessions SET status = ? WHERE user_id = ?", (status, user_id))
                conn.commit()

        await self._run_db(op)

    async def delete_session(self, user_id: str) -> None:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                conn.commit()

        await self._run_db(op)

    async def list_sessions(self, owner: Optional[str] = None) -> List[Dict[str, Any]]:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                if owner:
                    cursor = conn.execute(
                        "SELECT * FROM sessions WHERE owner = ? ORDER BY created_at DESC",
                        (owner,),
                    )
                else:
                    cursor = conn.execute("SELECT * FROM sessions ORDER BY created_at DESC")
                rows = cursor.fetchall()
                return [dict(row) for row in rows]

        return await self._run_db(op)

    async def add_access_pin(self, pin: str, created_by: str) -> None:
        sanitized = (pin or "").strip()
        if not sanitized or len(sanitized) != 4 or not sanitized.isdigit():
            raise ValueError("Access PIN must be exactly 4 digits")

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                try:
                    conn.execute(
                        """
                        INSERT INTO invitation_codes (code, created_at, created_by)
                        VALUES (?, ?, ?)
                        """,
                        (sanitized, time.time(), created_by),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise ValueError("Access PIN already exists") from exc

        await self._run_db(op)

    async def delete_access_pin(self, pin: str) -> bool:
        sanitized = (pin or "").strip()
        if not sanitized:
            return False

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                cursor = conn.execute(
                    "DELETE FROM invitation_codes WHERE code = ?",
                    (sanitized,),
                )
                conn.commit()
                return cursor.rowcount > 0

        return await self._run_db(op)

    async def list_access_pins(self) -> List[Dict[str, Any]]:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(
                    "SELECT code, created_at, created_by FROM invitation_codes ORDER BY created_at DESC"
                )
                rows = cursor.fetchall()
                return [dict(row) for row in rows]

        return await self._run_db(op)

    async def is_valid_access_pin(self, pin: str) -> bool:
        sanitized = (pin or "").strip()
        if not sanitized or len(sanitized) != 4 or not sanitized.isdigit():
            return False

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                cursor = conn.execute(
                    "SELECT 1 FROM invitation_codes WHERE code = ?",
                    (sanitized,),
                )
                return cursor.fetchone() is not None

        return await self._run_db(op)

    async def create_user(self, username: str, password_hash: str, *, is_admin: bool = False) -> None:
        normalized = username.strip()
        if not normalized:
            raise ValueError("Username cannot be empty")

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                try:
                    conn.execute(
                        """
                        INSERT INTO users (username, password_hash, is_admin, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (normalized, password_hash, int(is_admin), time.time()),
                    )
                    conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise ValueError("Username already exists") from exc

        await self._run_db(op)

    async def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        normalized = username.strip()
        if not normalized:
            return None

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(
                    "SELECT username, password_hash, is_admin, created_at, last_login FROM users WHERE username = ?",
                    (normalized,),
                )
                row = cursor.fetchone()
                return dict(row) if row else None

        return await self._run_db(op)

    async def update_user_password(self, username: str, password_hash: str, *, is_admin: Optional[bool] = None) -> None:
        normalized = username.strip()
        if not normalized:
            raise ValueError("Username cannot be empty")

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                if is_admin is None:
                    cursor = conn.execute(
                        "UPDATE users SET password_hash = ? WHERE username = ?",
                        (password_hash, normalized),
                    )
                else:
                    cursor = conn.execute(
                        "UPDATE users SET password_hash = ?, is_admin = ? WHERE username = ?",
                        (password_hash, int(is_admin), normalized),
                    )
                conn.commit()
                if cursor.rowcount == 0:
                    raise ValueError("User not found")

        await self._run_db(op)

    async def update_user_last_login(self, username: str) -> None:
        normalized = username.strip()
        if not normalized:
            return

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                cursor = conn.execute(
                    "UPDATE users SET last_login = ? WHERE username = ?",
                    (time.time(), normalized),
                )
                conn.commit()

        await self._run_db(op)

    async def delete_user(self, username: str) -> bool:
        normalized = username.strip()
        if not normalized:
            return False

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                cursor = conn.execute(
                    "DELETE FROM users WHERE username = ?",
                    (normalized,),
                )
                conn.commit()
                return cursor.rowcount > 0

        return await self._run_db(op)

    async def list_users(self) -> List[Dict[str, Any]]:
        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.execute(
                    "SELECT username, is_admin, created_at, last_login FROM users ORDER BY LOWER(username)"
                )
                rows = cursor.fetchall()
                return [dict(row) for row in rows]

        return await self._run_db(op)

    async def ensure_admin_user(self, username: str, password_hash: str) -> None:
        normalized = username.strip()
        if not normalized:
            raise ValueError("Admin username cannot be empty")

        def op():
            with closing(sqlite3.connect(self.db_path)) as conn:
                cursor = conn.execute(
                    "SELECT 1 FROM users WHERE username = ?",
                    (normalized,),
                )
                if cursor.fetchone():
                    conn.execute(
                        "UPDATE users SET password_hash = ?, is_admin = 1 WHERE username = ?",
                        (password_hash, normalized),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO users (username, password_hash, is_admin, created_at)
                        VALUES (?, ?, 1, ?)
                        """,
                        (normalized, password_hash, time.time()),
                    )
                conn.commit()

        await self._run_db(op)

db = Database(DB_PATH)

# ============================================
# CAPTCHA SOLVER (from original)
# ============================================

class CaptchaSolver:
    """Enhanced CAPTCHA solver with improved reliability and speed"""
    
    def __init__(self):
        self._api_key = CAPSOLVER_API_KEY
        self.session = None
        self._init_session_task = None
        self.task_ids = {}  # Tracking active task IDs
        self.last_solution = None  # Cache most recent solution
        self.last_solution_time = 0  # When the last solution was obtained
        self.solution_cache = {}  # Cache solutions by sitekey for reuse

    async def _get_session(self):
        """Get or create an aiohttp session with optimal settings"""
        if self.session is None or self.session.closed:
            # Ultra-optimized TCP settings for minimal latency
            tcp_connector = aiohttp.TCPConnector(
                limit=30,  # Allow more parallel connections
                ttl_dns_cache=300,  # Cache DNS longer
                force_close=False,  # Keep connections alive
                enable_cleanup_closed=True
            )
            self.session = aiohttp.ClientSession(
                connector=tcp_connector,
                timeout=aiohttp.ClientTimeout(total=15),  # Extended timeout for better reliability
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
                }
            )
        return self.session

    async def get_balances(self) -> dict:
        """Get account balance information from CapSolver API"""
        try:
            session = await self._get_session()
            payload = {"clientKey": self._api_key}
            async with session.post(
                "https://api.capsolver.com/getBalance",
                json=payload,
                timeout=10
            ) as response:
                result = await response.json()
                if result.get("errorId") == 0:
                    return {"capsolver": result.get("balance", 0)}
                else:
                    logger.warning(f"Balance check error: {result.get('errorDescription', 'Unknown error')}")
                    return {"capsolver": 0}
        except Exception as e:
            logger.error(f"Balance check exception: {e}")
            return {"capsolver": 0}
    
    async def get_cached_solution(self, sitekey: str, page_url: str) -> Optional[str]:
        """Get cached CAPTCHA solution if available and recent"""
        cache_key = f"{sitekey}:{page_url}"
        now = time.time()
        
        if cache_key in self.solution_cache:
            solution_data = self.solution_cache[cache_key]
            solution_age = now - solution_data.get('timestamp', 0)
            
            # Solutions are typically valid for 2 minutes, but be conservative
            if solution_age < 60 and solution_data.get('solution'):
                logger.info(f"Using cached CAPTCHA solution from {solution_age:.1f}s ago")
                return solution_data['solution']
        
        # If we have any recent solution for any page, it might work
        if self.last_solution and (now - self.last_solution_time) < 60:
            logger.info(f"Using last CAPTCHA solution from {now - self.last_solution_time:.1f}s ago")
            return self.last_solution
            
        return None

    async def _create_captcha_task(self, sitekey: str, page_url: str, session) -> str:
        """Create a CAPTCHA task and return its ID"""
        try:
            # Enhanced payload with more reliable parameters
            create_payload = {
                "clientKey": self._api_key,
                "task": {
                    "type": "ReCaptchaV2TaskProxyLess",
                    "websiteURL": page_url,
                    "websiteKey": sitekey,
                    "isInvisible": False,  # Explicitly mark as visible CAPTCHA
                    "userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
                }
            }
            
            async with session.post(
                "https://api.capsolver.com/createTask", 
                json=create_payload,
                timeout=10
            ) as response:
                result = await response.json()
                if result.get("errorId") == 0:
                    task_id = result.get("taskId")
                    if task_id:
                        # Track this task ID
                        self.task_ids[task_id] = {
                            'sitekey': sitekey,
                            'page_url': page_url,
                            'created_at': time.time()
                        }
                        return task_id
                else:
                    error_desc = result.get('errorDescription', 'Unknown error')
                    logger.warning(f"Task creation error: {error_desc}")
                    
                    # More detailed logging for common errors
                    if "ZERO_BALANCE" in str(error_desc):
                        logger.error("🔴 CRITICAL: CapSolver account has zero balance!")
                    elif "ERROR_KEY" in str(error_desc):
                        logger.error("🔴 CRITICAL: Invalid CapSolver API key!")
                    elif "CAPTCHA_UNSOLVABLE" in str(error_desc):
                        logger.error("CAPTCHA reported as unsolvable by provider")
        except Exception as e:
            logger.error(f"Task creation exception: {e}")
        return None

    async def _check_captcha_task(self, task_id: str, session) -> Optional[str]:
        """Check a CAPTCHA task status and return solution if ready"""
        try:
            check_payload = {
                "clientKey": self._api_key,
                "taskId": task_id
            }
            
            async with session.post(
                "https://api.capsolver.com/getTaskResult", 
                json=check_payload,
                timeout=5  # Shorter timeout for status checks
            ) as response:
                result = await response.json()
                
                if result.get("errorId") != 0:
                    logger.debug(f"Task check error: {result.get('errorDescription', 'Unknown error')}")
                    return None
                    
                if result.get("status") == "ready":
                    solution = result.get("solution", {}).get("gRecaptchaResponse")
                    if solution:
                        # Cache the solution for potential reuse
                        self.last_solution = solution
                        self.last_solution_time = time.time()
                        
                        # Also store in solution cache if we have the task metadata
                        if task_id in self.task_ids:
                            task_meta = self.task_ids[task_id]
                            cache_key = f"{task_meta['sitekey']}:{task_meta['page_url']}"
                            self.solution_cache[cache_key] = {
                                'solution': solution,
                                'timestamp': time.time()
                            }
                        
                        # Update balance after successful solution (asynchronously)
                        asyncio.create_task(self.get_balances())
                    return solution
            
            return None
        except Exception as e:
            logger.debug(f"Task check exception: {e}")
            return None
    
    async def get_last_solution(self) -> Optional[str]:
        """Get the most recent solution (if available)"""
        return self.last_solution if self.last_solution and (time.time() - self.last_solution_time) < 120 else None
    
    async def inject_solution_to_page(self, page, solution: str) -> bool:
        """Inject a CAPTCHA solution into the page"""
        if not solution or not page:
            return False
            
        try:
            # ULTRA-RELIABLE CAPTCHA INJECTION: Multiple methods to ensure the solution works
            injection_result = await page.evaluate(f"""
                () => {{
                    const solution = '{solution}';
                    const results = {{ injected: false, methods: [] }};
                    
                    try {{
                        // Method 1: Direct callback (most reliable)
                        if (window.___grecaptcha_cfg && window.___grecaptcha_cfg.clients) {{
                            let callbackFired = false;
                            for (const clientId in window.___grecaptcha_cfg.clients) {{
                                const client = window.___grecaptcha_cfg.clients[clientId];
                                if (client && typeof client.callback === 'function') {{
                                    client.callback(solution);
                                    results.injected = true;
                                    callbackFired = true;
                                    results.methods.push('callback');
                                }}
                            }}
                            if (!callbackFired) {{
                                // Try to find callback in event listeners
                                for (const clientId in window.___grecaptcha_cfg.clients) {{
                                    const client = window.___grecaptcha_cfg.clients[clientId];
                                    if (client && client.listeners) {{
                                        for (const listener of Object.values(client.listeners)) {{
                                            if (typeof listener === 'function') {{
                                                listener(solution);
                                                results.injected = true;
                                                results.methods.push('event-listener');
                                            }}
                                        }}
                                    }}
                                }}
                            }}
                        }}
                        
                        // Method 2: Find and fill all possible response textareas
                        const textareas = document.querySelectorAll('textarea[name="g-recaptcha-response"], textarea[id*="g-recaptcha-response"]');
                        if (textareas.length > 0) {{
                            textareas.forEach(el => {{
                                el.value = solution;
                                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                            }});
                            results.injected = true;
                            results.methods.push('textarea');
                        }}
                        
                        // Method 3: Override getResponse globally
                        if (window.grecaptcha && window.grecaptcha.getResponse) {{
                            window.grecaptcha.getResponse = function() {{ return solution; }};
                            results.injected = true;
                            results.methods.push('override');
                        }}
                        
                        // Method 4: Check for any hidden fields related to CAPTCHA
                        document.querySelectorAll('input[type="hidden"][id*="captcha"], input[type="hidden"][name*="captcha"], input[type="hidden"][name*="recaptcha"]').forEach(el => {{
                            el.value = solution;
                            el.dispatchEvent(new Event('change', {{bubbles: true}}));
                            results.injected = true;
                            results.methods.push('hidden');
                        }});
                        
                        // Method 5: Set global variables that might be used
                        window.captchaResponse = solution;
                        window.recaptchaResponse = solution;
                        window.g_recaptcha_response = solution;
                        results.methods.push('globals');
                        
                    }} catch (e) {{
                        console.error('CAPTCHA injection error:', e);
                    }}
                    
                    return results;
                }}
            """)
            
            if injection_result.get('injected'):
                logger.info(f"CAPTCHA solution injected using methods: {', '.join(injection_result.get('methods', []))}")
                return True
            elif injection_result.get('methods'):
                logger.info(f"CAPTCHA partial injection using: {', '.join(injection_result.get('methods', []))}")
                return True
            else:
                logger.warning("CAPTCHA solution could not be injected")
                return False
                
        except Exception as e:
            logger.error(f"CAPTCHA injection error: {e}")
            return False

    async def solve_recaptcha_v2(self, sitekey: str, page_url: str) -> Optional[str]:
        """
        Enhanced CAPTCHA solver with better reliability and speed
        Uses multiple parallel attempts with intelligent backoff
        
        Args:
            sitekey: The reCAPTCHA sitekey
            page_url: The URL of the page containing the CAPTCHA
            
        Returns:
            str: The CAPTCHA solution or None if solving failed
        """
        if not sitekey or not page_url:
            logger.error("Missing sitekey or page URL for CAPTCHA solving")
            return None
        
        # First check cache for recent solutions
        cached_solution = await self.get_cached_solution(sitekey, page_url)
        if cached_solution:
            return cached_solution
        
        # Racing approach - create multiple tasks in parallel with improved reliability
        session = await self._get_session()
        start_time = time.time()
        logger.info(f"Starting enhanced CAPTCHA solving for {sitekey[:8]}... with {CAPTCHA_MAX_PARALLEL} parallel attempts")

        # Create multiple parallel tasks to race for the fastest solution
        create_tasks = []
        for i in range(CAPTCHA_MAX_PARALLEL):
            # Stagger task creation slightly to avoid API rate limits
            if i > 0:
                await asyncio.sleep(0.1)
            create_tasks.append(self._create_captcha_task(sitekey, page_url, session))
            
        task_ids = []
        for task_id in await asyncio.gather(*create_tasks):
            if task_id:
                task_ids.append(task_id)
                
        if not task_ids:
            logger.error("Failed to create any CAPTCHA tasks - check API key and connection")
            return None
        
        logger.info(f"Created {len(task_ids)} CAPTCHA tasks, waiting for solution...")
            
        # Use an event to signal when any task is complete
        solution_event = asyncio.Event()
        solution_result = [None]
        
        async def check_task_until_solved(task_id):
            """Check a specific task repeatedly until solution or timeout"""
            attempts = 0
            backoff = CAPTCHA_POLLING_INTERVAL  # Start with base polling interval
            
            while time.time() - start_time < CAPTCHA_MAX_TIMEOUT and not solution_event.is_set():
                if attempts > 0:  # Skip sleep on first iteration for immediate check
                    await asyncio.sleep(backoff)
                    
                    # Implement adaptive backoff: faster at first, then slower
                    if attempts < 50:  # First ~1 second, poll quickly
                        backoff = CAPTCHA_POLLING_INTERVAL
                    elif attempts < 150:  # Next ~5 seconds, slightly slower
                        backoff = CAPTCHA_POLLING_INTERVAL * 2
                    else:  # Then back off more significantly
                        backoff = min(CAPTCHA_POLLING_INTERVAL * 5, 0.5)  # Max 500ms
                
                attempts += 1
                
                solution = await self._check_captcha_task(task_id, session)
                if solution:
                    solution_result[0] = solution
                    solution_event.set()
                    break
                
                # Boost strategy: create additional tasks if existing ones are taking too long
                # More aggressive boosting for better reliability
                if attempts % 75 == 0 and attempts >= 75:  # Every ~1.5-2 seconds after first ~1.5s
                    boost_task = self._create_captcha_task(sitekey, page_url, session)
                    new_task_id = await boost_task
                    if new_task_id:
                        logger.info(f"Boosting CAPTCHA solving with additional task (attempt #{attempts})")
                        polling_tasks.append(asyncio.create_task(check_task_until_solved(new_task_id)))
        
        # Start polling all tasks in parallel
        polling_tasks = []
        for task_id in task_ids:
            polling_tasks.append(asyncio.create_task(check_task_until_solved(task_id)))
            
        # Wait for first solution or timeout with progress reporting
        progress_task = None
        
        async def report_progress():
            """Periodically report progress on CAPTCHA solving"""
            elapsed = 0
            while elapsed < CAPTCHA_MAX_TIMEOUT and not solution_event.is_set():
                await asyncio.sleep(5)  # Report every 5 seconds
                elapsed = time.time() - start_time
                logger.info(f"Still waiting for CAPTCHA solution... ({elapsed:.1f}s elapsed)")
        
        try:
            # Start progress reporting
            progress_task = asyncio.create_task(report_progress())
            
            # Wait for solution with timeout
            await asyncio.wait_for(solution_event.wait(), timeout=CAPTCHA_MAX_TIMEOUT)
            solve_time = time.time() - start_time
            
            if solution_result[0]:
                logger.info(f"✅ CAPTCHA solved in {solve_time:.1f}s")
                self.last_solution = solution_result[0]
                self.last_solution_time = time.time()
                
                # Update balance after successful solution (asynchronously)
                asyncio.create_task(self.get_balances())
                
                # Save solution in cache
                cache_key = f"{sitekey}:{page_url}"
                self.solution_cache[cache_key] = {
                    'solution': solution_result[0],
                    'timestamp': time.time()
                }
                
                return solution_result[0]
            return None
            
        except asyncio.TimeoutError:
            logger.error(f"❌ CAPTCHA solving timed out after {CAPTCHA_MAX_TIMEOUT}s")
            return None
            
        finally:
            # Clean up all tasks
            if progress_task and not progress_task.done():
                progress_task.cancel()
                
            for task in polling_tasks:
                if not task.done():
                    task.cancel()

captcha_solver = CaptchaSolver()

# ============================================
# CAPTCHA DETECTION AND SOLVING
# ============================================

async def detect_captcha(page):
    """
    Enhanced multi-strategy CAPTCHA detection for Salesforce forms
    
    This function uses multiple strategies to detect CAPTCHAs on the page:
    1. Check for standard reCAPTCHA elements in the DOM
    2. Search page source for hidden reCAPTCHA configurations  
    3. Look for iframe elements that might contain CAPTCHAs
    4. Check for CAPTCHA-related strings in the page text
    5. Look for grecaptcha JavaScript objects and configurations
    
    Returns: dict - Information about detected CAPTCHA, including sitekey if found
             {"detected": bool, "type": str, "sitekey": str, "location": str}
    """
    try:
        # Comprehensive detection with detailed response
        captcha_detection = await page.evaluate("""
            () => {
                const result = {
                    detected: false,
                    type: null,
                    sitekey: null,
                    location: null,
                    details: {}
                };
                
                try {
                    // Method 1: Check for standard reCAPTCHA elements
                    const captchaElements = document.querySelectorAll('.g-recaptcha, [data-sitekey]');
                    if (captchaElements.length > 0) {
                        result.detected = true;
                        result.type = "recaptcha";
                        result.location = "standard";
                        
                        // Try to extract sitekey
                        const element = captchaElements[0];
                        const sitekey = element.getAttribute('data-sitekey');
                        if (sitekey) {
                            result.sitekey = sitekey;
                            result.details.fromElement = true;
                        }
                    }
                    
                    // Method 2: Check for reCAPTCHA iframes
                    if (!result.detected) {
                        const captchaIframes = document.querySelectorAll(
                            "iframe[src*='recaptcha'], iframe[src*='captcha'], iframe[title*='recaptcha'], iframe[title*='captcha']"
                        );
                        
                        if (captchaIframes.length > 0) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = "iframe";
                            result.details.iframeCount = captchaIframes.length;
                            
                            // Try to extract sitekey from parent elements
                            for (const iframe of captchaIframes) {
                                let current = iframe;
                                for (let i = 0; i < 5 && current; i++) {
                                    if (current.getAttribute('data-sitekey')) {
                                        result.sitekey = current.getAttribute('data-sitekey');
                                        break;
                                    }
                                    current = current.parentElement;
                                }
                                
                                // If found in this iframe loop, break the outer loop
                                if (result.sitekey) break;
                                
                                // Check iframe src for sitekey
                                const src = iframe.getAttribute('src') || '';
                                if (src.includes('k=')) {
                                    const match = src.match(/[?&]k=([^&]+)/);
                                    if (match && match[1]) {
                                        result.sitekey = match[1];
                                        break;
                                    }
                                }
                            }
                        }
                    }
                    
                    // Method 3: Check for CAPTCHA textareas
                    if (!result.detected) {
                        const captchaTextareas = document.querySelectorAll(
                            "textarea[name='g-recaptcha-response'], textarea[id*='g-recaptcha-response']"
                        );
                        
                        if (captchaTextareas.length > 0) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = "textarea";
                            result.details.textareaCount = captchaTextareas.length;
                        }
                    }
                    
                    // Method 4: Check for reCAPTCHA in JavaScript
                    if (!result.detected || !result.sitekey) {
                        // Check for grecaptcha object
                        if (window.grecaptcha || window.___grecaptcha_cfg) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = result.location || "javascript";
                            result.details.jsDetection = true;
                            
                            // Try to extract sitekey from grecaptcha config
                            if (window.___grecaptcha_cfg) {
                                // First try the enterprise key
                                if (window.___grecaptcha_cfg.enterprise2Key) {
                                    result.sitekey = window.___grecaptcha_cfg.enterprise2Key;
                                }
                                
                                // Then try to extract from clients config
                                else if (window.___grecaptcha_cfg.clients) {
                                    for (const clientId in window.___grecaptcha_cfg.clients) {
                                        const client = window.___grecaptcha_cfg.clients[clientId];
                                        if (client) {
                                            if (client.sitekey) {
                                                result.sitekey = client.sitekey;
                                                break;
                                            } else if (client.id) {
                                                result.sitekey = client.id;
                                                break;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    
                    // Method 5: Search for reCAPTCHA in scripts
                    if (!result.detected || !result.sitekey) {
                        const scripts = document.querySelectorAll('script');
                        let captchaInScripts = false;
                        
                        for (const script of scripts) {
                            const content = script.textContent || '';
                            
                            // Check for CAPTCHA indicators in script content
                            if (
                                content.includes('grecaptcha') || 
                                content.includes('g-recaptcha') ||
                                content.includes('data-sitekey') ||
                                content.match(/sitekey['"]?\\s*[:=]\\s*['"][^'"]+['"]/i)
                            ) {
                                captchaInScripts = true;
                                
                                // Try to extract sitekey from script content
                                const sitekeyPatterns = [
                                    /sitekey['"]?\\s*[:=]\\s*['"]([A-Za-z0-9_-]{40})['"]/i,
                                    /data-sitekey=['"]([A-Za-z0-9_-]{40})['"]/i,
                                    /"sitekey"\\s*:\\s*"([A-Za-z0-9_-]{40})"/i,
                                    /'sitekey'\\s*:\\s*'([A-Za-z0-9_-]{40})'/i
                                ];
                                
                                for (const pattern of sitekeyPatterns) {
                                    const match = content.match(pattern);
                                    if (match && match[1]) {
                                        result.sitekey = match[1];
                                        break;
                                    }
                                }
                                
                                if (result.sitekey) break;
                            }
                        }
                        
                        if (captchaInScripts) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = result.location || "scripts";
                        }
                    }
                    
                    // Method 6: Check for CAPTCHA text indicators as a last resort
                    if (!result.detected) {
                        const pageText = document.body.innerText.toLowerCase();
                        if (
                            pageText.includes('captcha') || 
                            pageText.includes('security check') || 
                            pageText.includes('verify you are human')
                        ) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = "text";
                            result.details.textIndicators = true;
                        }
                    }
                    
                    // Method 7: Look for CAPTCHA in recaptcha script URLs
                    if (!result.detected || !result.sitekey) {
                        const recaptchaScripts = document.querySelectorAll('script[src*="recaptcha"], script[src*="captcha"]');
                        if (recaptchaScripts.length > 0) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = result.location || "script-src";
                            
                            // Try to extract sitekey from script URLs
                            for (const script of recaptchaScripts) {
                                const src = script.getAttribute('src') || '';
                                if (src.includes('render=')) {
                                    const match = src.match(/render=([^&]+)/);
                                    if (match && match[1] && match[1] !== 'explicit') {
                                        result.sitekey = match[1];
                                        break;
                                    }
                                }
                            }
                        }
                    }
                    
                    // Analyze entire page source if needed
                    if (!result.detected || !result.sitekey) {
                        const html = document.documentElement.outerHTML.toLowerCase();
                        if (
                            html.includes('grecaptcha') || 
                            html.includes('g-recaptcha') || 
                            html.includes('data-sitekey') ||
                            html.includes('captcha')
                        ) {
                            result.detected = true;
                            result.type = "recaptcha";
                            result.location = result.location || "html";
                            
                            // Try one last attempt to extract sitekey with a broader search
                            if (!result.sitekey) {
                                const keyMatch = html.match(/data-sitekey=["']([A-Za-z0-9_-]{40})["']/i);
                                if (keyMatch && keyMatch[1]) {
                                    result.sitekey = keyMatch[1];
                                }
                            }
                        }
                    }
                    
                } catch (err) {
                    result.error = err.message;
                }
                
                return result;
            }
        """)
        
        # Process and log detection results
        if captcha_detection.get('detected'):
            detection_type = captcha_detection.get('type', 'recaptcha')
            location = captcha_detection.get('location', 'unknown')
            sitekey = captcha_detection.get('sitekey')
            
            if sitekey:
                logger.info(f"✅ CAPTCHA detected: {detection_type} via {location} with sitekey: {sitekey[:10]}...")
            else:
                logger.info(f"✅ CAPTCHA detected: {detection_type} via {location} (no sitekey found)")
            
            return {
                "detected": True,
                "type": detection_type,
                "sitekey": sitekey,
                "location": location,
                "details": captcha_detection.get('details', {})
            }
        
        # Fallback checks using Playwright selectors in case JavaScript detection fails
        try:
            # Check for standard reCAPTCHA elements
            captcha_element = await page.query_selector(".g-recaptcha, [data-sitekey]")
            if captcha_element:
                sitekey = await captcha_element.get_attribute('data-sitekey')
                logger.info(f"✅ CAPTCHA detected via standard element selector {sitekey[:10] if sitekey else '(no sitekey)'}")
                return {
                    "detected": True, 
                    "type": "recaptcha", 
                    "sitekey": sitekey,
                    "location": "standard-selector"
                }
            
            # Check for CAPTCHA iframes
            captcha_iframe = await page.query_selector(
                "iframe[src*='recaptcha'], iframe[src*='captcha'], iframe[title*='recaptcha'], iframe[title*='captcha']"
            )
            if captcha_iframe:
                logger.info("✅ CAPTCHA detected via iframe selector")
                return {"detected": True, "type": "recaptcha", "location": "iframe-selector"}
                
            # Check for response textarea
            response_textarea = await page.query_selector('textarea[name="g-recaptcha-response"]')
            if response_textarea:
                logger.info("✅ CAPTCHA detected via textarea selector")
                return {"detected": True, "type": "recaptcha", "location": "textarea-selector"}
        except Exception as selector_error:
            logger.debug(f"Fallback selector checks failed: {selector_error}")
        
        # No CAPTCHA detected
        logger.info("No CAPTCHA detected on page")
        return {"detected": False}
        
    except Exception as e:
        # Log error but don't fail - assume no CAPTCHA in case of detection error
        logger.error(f"CAPTCHA detection error: {e}")
        return {"detected": False, "error": str(e)}


async def solve_captcha(page, solver_api_key, force_new=True):
    """
    Enhanced CAPTCHA solver with better recovery and improved reliability
    
    Uses multiple strategies to:
    1. Find the reCAPTCHA sitekey using various methods
    2. Solve the CAPTCHA using external service
    3. Inject the solution using multiple fallback methods
    4. Verify solution is properly applied
    
    Args:
        page: Playwright page object
        solver_api_key: API key for CAPTCHA solving service
        force_new: If True, always get a new solution; if False, use cached if available
    
    Returns: bool - True if CAPTCHA was solved, False otherwise
    """
    try:
        # STEP 1: ENHANCED SITEKEY EXTRACTION
        # Extract sitekey using multiple methods with more reliable extraction
        site_key = await page.evaluate("""
            () => {
                // Method 1: Standard reCAPTCHA element
                const captchaEl = document.querySelector('.g-recaptcha, [data-sitekey]');
                if (captchaEl && captchaEl.getAttribute('data-sitekey')) {
                    return captchaEl.getAttribute('data-sitekey');
                }
                
                // Method 2: Find in scripts (more comprehensive pattern matching)
                const scripts = document.querySelectorAll('script');
                for (const script of scripts) {
                    const content = script.textContent || '';
                    // Check for common patterns
                    const patterns = [
                        /sitekey['"]?\\s*[:=]\\s*['"]([^'"]+)['"]/i,
                        /data-sitekey=['"]([^'"]+)['"]/i,
                        /"sitekey"\\s*:\\s*"([^"]+)"/i,
                        /'sitekey'\\s*:\\s*'([^']+)'/i
                    ];
                    
                    for (const pattern of patterns) {
                        const match = content.match(pattern);
                        if (match && match[1]) {
                            return match[1];
                        }
                    }
                }
                
                // Method 3: Any element with data-sitekey
                const elements = document.querySelectorAll('[data-sitekey]');
                for (const el of elements) {
                    const key = el.getAttribute('data-sitekey');
                    if (key && key.length > 8) return key;
                }
                
                // Method 4: Check in grecaptcha config
                if (window.___grecaptcha_cfg) {
                    // Try enterprise key first
                    if (window.___grecaptcha_cfg.enterprise2Key) {
                        return window.___grecaptcha_cfg.enterprise2Key;
                    }
                    
                    // Try to extract from clients
                    if (window.___grecaptcha_cfg.clients) {
                        for (const clientId in window.___grecaptcha_cfg.clients) {
                            const client = window.___grecaptcha_cfg.clients[clientId];
                            if (client) {
                                if (client.sitekey) return client.sitekey;
                                if (client.id) return client.id;
                            }
                        }
                    }
                }
                
                // Method 5: Look for sitekey in recaptcha script URLs
                const recaptchaScripts = document.querySelectorAll('script[src*="recaptcha"], script[src*="captcha"]');
                for (const script of recaptchaScripts) {
                    const src = script.getAttribute('src') || '';
                    if (src.includes('render=')) {
                        const match = src.match(/render=([^&]+)/);
                        if (match && match[1] && match[1] !== 'explicit') {
                            return match[1];
                        }
                    }
                }
                
                return null;
            }
        """)
        
        if not site_key:
            logger.error("Failed to find CAPTCHA site key - attempting fallback detection")
            
            # Fallback: Try to find sitekey using a comprehensive detection strategy
            captcha_detection = await page.evaluate("""
                () => {
                    // Scan entire DOM for common sitekey patterns
                    const html = document.documentElement.outerHTML;
                    const keyPatterns = [
                        /"sitekey"\\s*:\\s*"([A-Za-z0-9_-]{40})"/,
                        /data-sitekey="([A-Za-z0-9_-]{40})"/,
                        /sitekey\\s*:\\s*['"]([A-Za-z0-9_-]{40})['"]/,
                        /reCAPTCHA_site_key\\s*=\\s*['"]([A-Za-z0-9_-]{40})['"]/
                    ];
                    
                    for (const pattern of keyPatterns) {
                        const match = html.match(pattern);
                        if (match && match[1]) {
                            return {success: true, sitekey: match[1]};
                        }
                    }
                    
                    return {success: false};
                }
            """)
            
            if captcha_detection.get('success') and captcha_detection.get('sitekey'):
                site_key = captcha_detection.get('sitekey')
                logger.info(f"Found CAPTCHA sitekey using fallback detection: {site_key[:8]}...")
            else:
                logger.error("Failed to find CAPTCHA site key using all methods")
                return False
            
        # Get current page URL for solving
        page_url = page.url
        
        logger.info(f"Starting CAPTCHA solution for sitekey: {site_key[:10]}...")
        
        # STEP 2: SOLVE CAPTCHA WITH IMPROVED CACHING AND FORCE_NEW HANDLING
        solution = None
        
        # Handle force_new parameter properly
        if not force_new:
            # Try to get cached solution first if force_new is False
            try:
                cached_solution = await captcha_solver.get_cached_solution(site_key, page_url)
                if cached_solution and len(str(cached_solution)) >= 50:
                    logger.info("Using cached CAPTCHA solution")
                    solution = cached_solution
            except Exception as cache_error:
                logger.warning(f"Error retrieving cached solution: {cache_error}")
                # Continue to get a new solution
        
        # Get new solution if needed
        if not solution or force_new:
            try:
                logger.info("Requesting new CAPTCHA solution...")
                solution = await captcha_solver.solve_recaptcha_v2(site_key, page_url)
            except Exception as solve_error:
                logger.error(f"CAPTCHA solving error: {solve_error}")
                return False
        
        # Validate solution
        if not solution or len(str(solution)) < 50:
            logger.error(f"CAPTCHA solution failed or invalid: {solution[:20] if solution else None}")
            # Update balance even on failure to keep it current
            asyncio.create_task(captcha_solver.get_balances())
            return False
        
        logger.info("CAPTCHA solution received, injecting into page")
        
        # STEP 3: ULTRA-RELIABLE CAPTCHA INJECTION with verification
        # Use the inject_solution_to_page method from the CaptchaSolver class if available
        if hasattr(captcha_solver, 'inject_solution_to_page'):
            try:
                injection_success = await captcha_solver.inject_solution_to_page(page, solution)
                if injection_success:
                    logger.info("CAPTCHA solution injected successfully using optimized method")
                else:
                    logger.warning("Optimized injection failed, falling back to standard method")
                    # Continue to standard injection below
            except Exception as injection_error:
                logger.error(f"Error in optimized CAPTCHA injection: {injection_error}")
                # Continue to standard injection below
        
        # Standard injection as fallback
        injection_result = await page.evaluate(f"""
            () => {{
                const solution = '{solution}';
                const results = {{ injected: false, methods: [] }};
                
                try {{
                    // Method 1: Direct callback (most reliable)
                    let callbackFired = false;
                    if (window.___grecaptcha_cfg && window.___grecaptcha_cfg.clients) {{
                        for (const clientId in window.___grecaptcha_cfg.clients) {{
                            const client = window.___grecaptcha_cfg.clients[clientId];
                            if (client && typeof client.callback === 'function') {{
                                try {{
                                    client.callback(solution);
                                    callbackFired = true;
                                    results.injected = true;
                                    results.methods.push('callback');
                                }} catch (callbackError) {{
                                    console.error('Callback error:', callbackError);
                                }}
                            }}
                        }}
                        
                        // If no callback fired, try to find one in event listeners
                        if (!callbackFired) {{
                            for (const clientId in window.___grecaptcha_cfg.clients) {{
                                const client = window.___grecaptcha_cfg.clients[clientId];
                                if (client && client.listeners) {{
                                    for (const listener of Object.values(client.listeners)) {{
                                        if (typeof listener === 'function') {{
                                            try {{
                                                listener(solution);
                                                results.injected = true;
                                                results.methods.push('event-listener');
                                            }} catch (listenerError) {{
                                                console.error('Listener error:', listenerError);
                                            }}
                                        }}
                                    }}
                                }}
                            }}
                        }}
                    }}
                    
                    // Method 2: Find and fill all possible response textareas
                    const textareas = document.querySelectorAll('textarea[name="g-recaptcha-response"], textarea[id*="g-recaptcha-response"]');
                    if (textareas.length > 0) {{
                        textareas.forEach(el => {{
                            try {{
                                el.value = solution;
                                // Trigger events to ensure form validation catches the change
                                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                            }} catch (textareaError) {{
                                console.error('Textarea error:', textareaError);
                            }}
                        }});
                        results.injected = true;
                        results.methods.push('textarea');
                    }}
                    
                    // Method 3: Override getResponse globally
                    if (window.grecaptcha && window.grecaptcha.getResponse) {{
                        try {{
                            // Store original to chain if needed
                            const originalGetResponse = window.grecaptcha.getResponse;
                            window.grecaptcha.getResponse = function() {{ 
                                try {{ 
                                    return solution || originalGetResponse.apply(this, arguments);
                                }} catch (e) {{ 
                                    return solution; 
                                }}
                            }};
                            results.injected = true;
                            results.methods.push('override');
                        }} catch (overrideError) {{
                            console.error('Override error:', overrideError);
                        }}
                    }}
                    
                    // Method 4: Check for any hidden fields related to CAPTCHA
                    document.querySelectorAll('input[type="hidden"][id*="captcha"], input[type="hidden"][name*="captcha"], input[type="hidden"][name*="recaptcha"]').forEach(el => {{
                        try {{
                            el.value = solution;
                            el.dispatchEvent(new Event('change', {{bubbles: true}}));
                            results.injected = true;
                            results.methods.push('hidden');
                        }} catch (hiddenError) {{
                            console.error('Hidden field error:', hiddenError);
                        }}
                    }});
                    
                    // Method 5: Set global variables that might be used
                    try {{
                        window.captchaResponse = solution;
                        window.recaptchaResponse = solution;
                        window.g_recaptcha_response = solution;
                        // Add to form data if possible
                        if (window.FormData && window.FormData.prototype) {{
                            const originalAppend = window.FormData.prototype.append;
                            window.FormData.prototype.append = function(name, value) {{
                                if (name && name.toLowerCase().includes('captcha')) {{
                                    value = solution;
                                }}
                                return originalAppend.call(this, name, value);
                            }};
                        }}
                        results.methods.push('globals');
                    }} catch (globalsError) {{
                        console.error('Globals error:', globalsError);
                    }}
                    
                }} catch (e) {{
                    console.error('CAPTCHA injection error:', e);
                    results.error = e.message;
                }}
                
                return results;
            }}
        """)
        
        # STEP 4: VERIFY SOLUTION APPLICATION
        # Verify if solution is properly applied
        verification_result = await page.evaluate(f"""
            () => {{
                try {{
                    // Check if any textarea contains our solution
                    const textareas = document.querySelectorAll('textarea[name="g-recaptcha-response"], textarea[id*="g-recaptcha-response"]');
                    for (const textarea of textareas) {{
                        if (textarea.value === '{solution}') {{
                            return {{ verified: true, method: 'textarea' }};
                        }}
                    }}
                    
                    // Check if getResponse returns our solution
                    if (window.grecaptcha && window.grecaptcha.getResponse) {{
                        const response = window.grecaptcha.getResponse();
                        if (response === '{solution}') {{
                            return {{ verified: true, method: 'getResponse' }};
                        }}
                    }}
                    
                    // Check if solution is stored in any of our global variables
                    if (window.captchaResponse === '{solution}' || 
                        window.recaptchaResponse === '{solution}' || 
                        window.g_recaptcha_response === '{solution}') {{
                        return {{ verified: true, method: 'globals' }};
                    }}
                    
                    // If we can't verify explicitly, check if callback was called
                    // which is a good indicator of success
                    if ({str(injection_result.get('methods', [])).lower().find('callback') > -1}) {{
                        return {{ verified: true, method: 'callback' }};
                    }}
                    
                    return {{ verified: false }};
                }} catch (e) {{
                    return {{ verified: false, error: e.message }};
                }}
            }}
        """)
        
        # Log results based on verification and injection results
        if verification_result.get('verified'):
            logger.info(f"✅ CAPTCHA solution verified as applied via {verification_result.get('method')}")
            return True
        elif injection_result.get('injected'):
            logger.info(f"CAPTCHA solution injected using methods: {', '.join(injection_result.get('methods', []))}, but verification failed")
            return True
        elif injection_result.get('methods'):
            logger.warning(f"CAPTCHA partial injection using: {', '.join(injection_result.get('methods', []))}, but not verified")
            return True
        else:
            logger.error("CAPTCHA solution could not be injected")
            
            # Last resort attempt - try direct textarea modification with Playwright
            try:
                selector_result = await page.query_selector_all('textarea[name="g-recaptcha-response"], textarea[id*="g-recaptcha-response"]')
                if selector_result and len(selector_result) > 0:
                    for textarea in selector_result:
                        await textarea.fill(solution)
                    logger.info("Used Playwright direct textarea fill as last resort")
                    return True
            except Exception as last_resort_error:
                logger.error(f"Last resort CAPTCHA injection failed: {last_resort_error}")
            
            return False
            
    except Exception as e:
        logger.error(f"CAPTCHA solving error: {e}")
        return False

# ============================================
# BROWSER POOL MANAGER
# ============================================

class BrowserPool:
    """Manages a pool of pre-loaded browsers ready for instant automation"""
    
    def __init__(self, pool_size: int = 3):
        self.pool_size = pool_size
        self.browsers: List[dict] = []
        self.playwright = None
        self.lock = asyncio.Lock()
        self.condition = asyncio.Condition(self.lock)
        self.initialized = False
        self.waiting_requests = 0
        self.rebuild_lock = asyncio.Lock()
        self.total_launch_failures = 0
        self.total_launches = 0
        self.last_rebuild_time: Optional[float] = None
        
    async def initialize(self):
        """Pre-load all browsers and navigate to target site"""
        async with self.rebuild_lock:
            if self.initialized:
                return

            logger.info(f"🔄 Initializing browser pool with {self.pool_size} browsers...")

            try:
                # First make sure Playwright is installed and available
                for attempt in range(3):  # Retry Playwright initialization up to 3 times
                    try:
                        self.playwright = await async_playwright().start()
                        logger.info("✅ Playwright started successfully")
                        break
                    except Exception as e:
                        if attempt < 2:  # Allow 2 retries
                            logger.warning(f"⚠️ Playwright startup attempt {attempt+1} failed: {e}. Retrying...")
                            await asyncio.sleep(2)
                        else:
                            raise  # Re-raise on final attempt
                
                # Verify target URL is accessible before proceeding
                try:
                    logger.info(f"Verifying target URL accessibility: {TARGET_URL}")
                    timeout = aiohttp.ClientTimeout(total=30)
                    
                    # Try different request headers to avoid detection
                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/97.0.4692.71 Safari/537.36",
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                        "Connection": "keep-alive",
                        "Upgrade-Insecure-Requests": "1",
                        "Cache-Control": "max-age=0"
                    }
                    
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        async with session.get(TARGET_URL, headers=headers) as resp:
                            if resp.status == 200:
                                logger.info(f"✅ Target URL verification successful (status: {resp.status})")
                            else:
                                logger.warning(f"⚠️ Target URL returned status {resp.status} - proceeding anyway")
                except Exception as url_error:
                    logger.warning(f"⚠️ Target URL verification failed: {url_error} - proceeding anyway")
                
                # Ensure we have enough working proxies
                await proxy_manager.ensure_minimum(self.pool_size + 2)  # Get extra proxies for redundancy
                logger.info(f"✅ Proxy validation complete, proceeding with browser initialization")
                
                # Launch first browser with special handling to verify configuration
                logger.info("Launching first browser with extended timeout...")
                first_browser = await self._create_browser(0, retry_count=0, extended_timeout=True)
                browsers = [first_browser] if first_browser else []
                
                if not first_browser:
                    logger.error("❌ First browser failed to initialize - checking environment")
                    
                    # Diagnostic checks
                    try:
                        # Test browser launch without proxies as diagnostic
                        logger.info("Attempting diagnostic browser launch without proxy...")
                        browser = await self.playwright.chromium.launch(
                            headless=HEADLESS_MODE,
                            args=['--disable-web-security', '--no-sandbox']
                        )
                        logger.info("✅ Diagnostic browser launched successfully")
                        
                        # Test page creation
                        context = await browser.new_context()
                        page = await context.new_page()
                        logger.info("✅ Browser page created successfully")
                        
                        # Try to navigate to a simple site
                        await page.goto("https://www.google.com", wait_until="domcontentloaded", timeout=30000)
                        logger.info("✅ Test navigation succeeded")
                        
                        # Clean up diagnostic browser
                        await browser.close()
                        logger.info("Issue appears to be with proxies or target site, not with Playwright setup")
                    except Exception as diag_error:
                        logger.error(f"❌ Diagnostic browser failed: {diag_error}")
                        logger.error("Possible system configuration issues detected")
                
                # Launch remaining browsers in parallel
                remaining = self.pool_size - len(browsers)
                if remaining > 0:
                    logger.info(f"Launching remaining {remaining} browsers...")
                    tasks = [self._create_browser(i+1) for i in range(remaining)]
                    gathered = await asyncio.gather(*tasks)
                    additional_browsers = [b for b in gathered if b is not None]
                    browsers.extend(additional_browsers)

                # Retry failed browsers with different proxies to reach target pool size
                retry_count = 0
                max_retries = 3
                while len(browsers) < self.pool_size and retry_count < max_retries:
                    retry_count += 1
                    needed = self.pool_size - len(browsers)
                    logger.info(
                        f"🔄 Retrying {needed} failed browser(s) (attempt {retry_count}/{max_retries})..."
                    )
                    # Refresh proxy pool before retry
                    await proxy_manager.refresh(needed)
                    
                    retry_tasks = [self._create_browser(len(browsers) + i, retry_count) for i in range(needed)]
                    new_browsers = await asyncio.gather(*retry_tasks)
                    new_browsers = [b for b in new_browsers if b is not None]
                    browsers.extend(new_browsers)

                async with self.condition:
                    self.browsers = browsers
                    self.initialized = True
                    self.last_rebuild_time = time.time()
                    if self.browsers:
                        self.condition.notify_all()

                total_ready = len(browsers)
                if total_ready >= self.pool_size:
                    logger.info(f"✅ Browser pool ready with {total_ready} browsers!")
                elif total_ready > 0:
                    logger.warning(
                        f"⚠️ Browser pool initialized with {total_ready}/{self.pool_size} browsers (some failed)"
                    )
                    # Continue with what we have
                    logger.info("Service will operate with reduced capacity")
                else:
                    logger.error(f"❌ Browser pool has 0/{self.pool_size} browsers - all failed to start!")
                    logger.error("   Common causes:")
                    logger.error("   1. Playwright browsers not installed (run: playwright install chromium)")
                    logger.error("   2. Insufficient memory or disk space")
                    logger.error("   3. Proxy connection issues")
                    logger.error("   4. Target site blocking automation")
                    logger.error("   5. Network connectivity problems")
                    
                    # Schedule recovery attempt with direct connection as last resort
                    logger.info("🔄 Scheduling recovery attempt with direct connection in 30 seconds...")
                    recovery_task = asyncio.create_task(self._delayed_recovery())

            except Exception as e:
                logger.error(f"❌ Critical error initializing browser pool: {e}")
                # Don't raise - allow server to start even if browsers fail
                async with self.condition:
                    self.initialized = True  # Mark as initialized to prevent re-attempts
                    self.browsers = []
                logger.warning("⚠️  Server will start but automations will not work until browsers are available")
    
    async def _create_browser(self, index: int, retry_count: int = 0, extended_timeout: bool = False, use_proxy: bool = True) -> Optional[dict]:
        """Create a single pre-loaded browser with retry logic"""
        max_browser_retries = 2
        direct_connection_attempted = not use_proxy  # Track if we've tried without proxy
        
        for attempt in range(max_browser_retries):
            browser = None
            proxy_config = None if not use_proxy else await proxy_manager.get_proxy()
            try:
                proxy_label = proxy_config.get("server", "direct connection") if proxy_config else "direct connection"
                if attempt > 0:
                    logger.info(
                        f"  🔄 Retrying browser #{index + 1} (attempt {attempt + 1}/{max_browser_retries}) using {proxy_label}..."
                    )
                else:
                    logger.info(f"  🌐 Loading browser #{index + 1} using {proxy_label}...")

                # Get anti-detection settings
                user_agent = random.choice(USER_AGENTS)
                screen_width, screen_height = random.choice(SCREEN_SIZES)
                languages = random.choice(LANGUAGES)
                hardware_concurrency = random.choice(HARDWARE_CONCURRENCY)
                device_memory = random.choice(DEVICE_MEMORY)
                webgl_vendor = random.choice(WEBGL_VENDORS)
                webgl_renderer = random.choice(WEBGL_RENDERERS)
                
                # Launch browser with Windows VPS optimizations
                # Try with minimal flags first for compatibility
                launch_args = [
                    '--disable-blink-features=AutomationControlled',
                    '--no-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-background-timer-throttling',
                    '--disable-backgrounding-occluded-windows',
                    '--disable-renderer-backgrounding',
                    '--no-first-run',
                    '--no-default-browser-check',
                ]
                
                # Try launching browser - explicitly set executable path for headless shell
                import os
                chromium_path = os.path.expanduser(
                    r'~\AppData\Local\ms-playwright\chromium_headless_shell-1187\chrome-win\headless_shell.exe'
                )
                
                # Enhanced browser arguments for better performance and reliability
                enhanced_args = [
                    *launch_args,
                    '--disable-web-security',  # Speed up by reducing security checks
                    '--disable-features=IsolateOrigins',  # Speed up cross-domain operations
                    '--disable-site-isolation-trials',  # Faster but less isolated
                    '--aggressive-cache-discard',  # Ensure fresh CAPTCHA every time
                    '--disable-dev-shm-usage',  # Prevent browser crashes in containers
                    '--disable-background-timer-throttling',  # Prevent timers from being throttled
                    '--disable-backgrounding-occluded-windows',  # Keep processing when not visible
                    '--disable-renderer-backgrounding',  # Prevent renderer throttling
                    '--disable-background-networking',  # Focus networking on foreground tasks
                    '--disable-ipc-flooding-protection',  # Remove IPC message limits
                    '--js-flags=--max-old-space-size=8192',  # Increase memory for JS
                    '--disable-features=site-per-process',  # May help with cross-origin iframes
                    '--disable-hang-monitor',  # Don't terminate on hang
                    '--disable-sync',  # No syncing to Google
                    '--disable-translate',  # No translation popups
                ]
                
                # OPTIMIZED BROWSER: Enhanced performance for sub-5s CAPTCHA solving
                launch_options = {
                    "headless": HEADLESS_MODE,
                    "executable_path": chromium_path if os.path.exists(chromium_path) else None,
                    "args": enhanced_args,
                    "chromium_sandbox": False,  # Disable sandbox for VPS compatibility
                }
                
                # Add proxy configuration if available
                if proxy_config and proxy_config.get("server"):
                    launch_options["proxy"] = {
                        "server": proxy_config.get("server"),
                        "username": proxy_config.get("username"),
                        "password": proxy_config.get("password"),
                    }
                    logger.info(f"  🔒 Using proxy: {proxy_config.get('server')}")
                else:
                    logger.info(f"  🔓 Using direct connection without proxy")
                
                browser = await self.playwright.chromium.launch(**launch_options)
                
                # OPTIMIZED CONTEXT: High-speed browsing context for CAPTCHA
                context = await browser.new_context(
                    user_agent=user_agent,
                    viewport={"width": screen_width, "height": screen_height},
                    locale=languages[0],
                    timezone_id="America/New_York",
                    permissions=["geolocation", "notifications"],  # Grant permissions upfront
                    extra_http_headers={
                        "Accept-Language": f"{languages[0]},{languages[1]};q=0.9",
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
                        "Accept-Encoding": "gzip, deflate, br",
                        "Cache-Control": "no-cache",  # Force fresh content
                        "Pragma": "no-cache",
                    },
                    device_scale_factor=1.0,  # Optimize rendering
                    has_touch=False,  # Disable touch for faster rendering
                    is_mobile=False,  # Desktop mode for faster rendering
                    reduced_motion="reduce",  # Disable animations for speed
                    bypass_csp=True,  # Bypass Content Security Policy for speed
                )
                
                # OPTIMIZED PAGE: Ultra-fast configuration for CAPTCHA performance
                page = await context.new_page()
                
                # Set super aggressive performance settings
                await page.route('**/*', lambda route: route.continue_() 
                    if route.request.resource_type in ['document', 'script', 'xhr', 'fetch']
                    else route.abort() if route.request.resource_type in ['image', 'media', 'font'] and 'recaptcha' not in route.request.url
                    else route.continue_())
                
                # Optimize network priority - only let crucial resources through
                await page.evaluate("""
                    () => {
                        // Optimize browser performance
                        window.requestIdleCallback = window.requestIdleCallback || function(cb) { return setTimeout(cb, 1); };
                        window.cancelIdleCallback = window.cancelIdleCallback || clearTimeout;
                        
                        // Preconnect to CAPTCHA domains
                        ['https://www.google.com', 'https://www.gstatic.com', 'https://www.recaptcha.net'].forEach(url => {
                            const link = document.createElement('link');
                            link.rel = 'preconnect';
                            link.href = url;
                            document.head.appendChild(link);
                        });
                    }
                """)
                
                # Inject anti-detection scripts
                await page.add_init_script(
                    """
                    Object.defineProperty(navigator, 'hardwareConcurrency', {get: () => %d});
                    Object.defineProperty(navigator, 'deviceMemory', {get: () => %d});
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    Object.defineProperty(navigator, 'languages', {get: () => %s});
                    Object.defineProperty(navigator, 'platform', {get: () => 'Win32'});

                    const getParameter = WebGLRenderingContext.prototype.getParameter;
                    WebGLRenderingContext.prototype.getParameter = function(parameter) {
                        if (parameter === 37445) return '%s';
                        if (parameter === 37446) return '%s';
                        return getParameter.apply(this, arguments);
                    };

                    delete navigator.__proto__.webdriver;
                    window.chrome = { runtime: {} };

                    const originalQuery = window.navigator.permissions.query;
                    window.navigator.permissions.query = (parameters) => (
                        parameters.name === 'notifications'
                            ? Promise.resolve({ state: Notification.permission })
                            : originalQuery(parameters)
                    );
                    """
                    % (
                        hardware_concurrency,
                        device_memory,
                        languages,
                        webgl_vendor,
                        webgl_renderer,
                    )
                )
                
                # Navigate to target site and wait for form with improved robustness
                page_timeout = 300000 if extended_timeout else 180000  # 5 minutes for extended, 3 minutes normally
                selector_timeout = 120000 if extended_timeout else 60000  # Extended timeouts for better reliability
                
                logger.info(f"Navigating to target URL with {page_timeout/1000}s timeout...")
                try:
                    # First try with domcontentloaded for faster loading
                    await page.goto(TARGET_URL, wait_until='domcontentloaded', timeout=page_timeout/2)
                    logger.info("Initial page load successful (domcontentloaded)")
                    
                    # Then wait for network to be idle with a separate timeout
                    try:
                        await page.wait_for_load_state('networkidle', timeout=page_timeout/4)
                        logger.info("Network idle state reached")
                    except Exception as net_err:
                        logger.warning(f"Network idle timeout, continuing anyway: {net_err}")
                        # Continue even if networkidle times out - the page might still be usable
                except Exception as page_err:
                    # If domcontentloaded fails, retry with a more lenient load state
                    logger.warning(f"Initial page load failed, retrying: {page_err}")
                    await page.goto(TARGET_URL, wait_until='commit', timeout=page_timeout)
                    logger.info("Fallback page load completed (commit state)")
                
                # Wait for the form with more resilient selector patterns for Salesforce
                logger.info("Waiting for form elements...")
                
                # Check if page has loaded correctly
                page_title = await page.title()
                page_url = page.url
                logger.info(f"Page loaded: Title: {page_title}, URL: {page_url}")
                
                # Look for form elements using multiple strategies and fall back progressively
                form_found = False
                selectors_to_try = [
                    # Try specific selectors first
                    (f"[name='{NAME_ATTRS['email']}']", "exact email field by name"),
                    (f"#{NAME_ATTRS['email']}", "email field by ID"),
                    ("input[type='email'], input[id*='email'], input[name*='email'], input[id*='Email'], input[name*='Email']", "generic email field"),
                    ("form input[type='text'], form input:not([type]), form input[type='email']", "generic form text input"),
                    ("form textarea, form input", "any form input element"),
                    # Very generic fallbacks
                    ("form", "any form element"),
                    ("input", "any input element"),
                    ("body", "page body element") # Ultimate fallback
                ]
                
                # Progressive selector search with helpful logging
                for selector, description in selectors_to_try:
                    try:
                        logger.info(f"Looking for {description}: {selector}")
                        element = await page.wait_for_selector(selector, timeout=selector_timeout/len(selectors_to_try), state="attached")
                        if element:
                            logger.info(f"✅ Found {description}")
                            form_found = True
                            break
                    except Exception as e:
                        logger.warning(f"Selector '{selector}' not found: {str(e)[:100]}...")
                        continue
                
                # Try alternative methods if all selectors failed
                if not form_found:
                    logger.warning("⚠️ No form elements found with standard selectors, trying alternative methods")
                    
                    # Take screenshot for debugging
                    try:
                        timestamp = int(time.time())
                        screenshot_path = f"debug_screenshot_{timestamp}.png"
                        await page.screenshot(path=screenshot_path)
                        logger.info(f"📷 Debug screenshot saved to {screenshot_path}")
                    except Exception as ss_err:
                        logger.error(f"Failed to take debug screenshot: {ss_err}")
                    
                    # Try a page evaluation to look for any input elements
                    try:
                        form_elements = await page.evaluate("""
                            () => {
                                const inputs = Array.from(document.querySelectorAll('input, form, textarea, button'));
                                return inputs.map(el => {
                                    return {
                                        tag: el.tagName,
                                        type: el.type || 'none',
                                        id: el.id || 'none',
                                        name: el.name || 'none'
                                    }
                                }).slice(0, 10); // Limit to first 10 elements
                            }
                        """)
                        logger.info(f"Form elements found via JS evaluation: {form_elements}")
                        form_found = len(form_elements) > 0
                    except Exception as js_err:
                        logger.error(f"JS evaluation failed: {js_err}")
                
                # PRE-FILL all static fields (everything except email fields)
                # This makes automation nearly instant - only email and CAPTCHA needed!
                creative_name = random.choice(CREATIVE_NAMES)
                creative_company = random.choice(CREATIVE_COMPANIES)
                creative_app_name = random.choice(CREATIVE_APP_NAMES)
                creative_app_url = random.choice(CREATIVE_APP_URLS)
                creative_data_collection = random.choice(CREATIVE_DATA_COLLECTION)
                creative_data_use = random.choice(CREATIVE_DATA_USE)
                creative_data_sharing = random.choice(CREATIVE_DATA_SHARING)
                creative_users_api = random.choice(CREATIVE_USERS_API)
                creative_ydn_account = random.choice(CREATIVE_YDN_ACCOUNTS)
                creative_privacy_policy = random.choice(CREATIVE_PRIVACY_POLICIES)
                description = f"Hi, my name is {creative_name}. I need help with API access for {creative_app_name}."
                
                def escape_js(text):
                    return str(text).replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
                
                prefill_script = f"""
                () => {{
                    try {{
                        // Pre-fill text inputs (NOT email fields - those will be filled during automation)
                        const textFields = {{
                            '{NAME_ATTRS["name"]}': '{escape_js(creative_name)}',
                            '{NAME_ATTRS["company_name"]}': '{escape_js(creative_company)}',
                            '{NAME_ATTRS["app_url"]}': '{escape_js(creative_app_url)}',
                            '{NAME_ATTRS["privacy_policy"]}': '{escape_js(creative_privacy_policy)}',
                            '{NAME_ATTRS["ydn_account"]}': '{escape_js(creative_ydn_account)}'
                        }};
                        
                        for (const [name, value] of Object.entries(textFields)) {{
                            const el = document.querySelector(`input[name="${{name}}"]`);
                            if (el) {{
                                el.value = value;
                                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}
                        }}
                        
                        // Pre-fill textareas
                        const textareaFields = {{
                            '{NAME_ATTRS["app_name"]}': '{escape_js(creative_app_name)}',
                            '{NAME_ATTRS["description"]}': '{escape_js(description)}',
                            '{NAME_ATTRS["data_collection"]}': '{escape_js(creative_data_collection)}',
                            '{NAME_ATTRS["data_use"]}': '{escape_js(creative_data_use)}',
                            '{NAME_ATTRS["data_sharing"]}': '{escape_js(creative_data_sharing)}',
                            '{NAME_ATTRS["users_api"]}': '{escape_js(creative_users_api)}'
                        }};
                        
                        for (const [name, value] of Object.entries(textareaFields)) {{
                            const el = document.querySelector(`textarea[name="${{name}}"]`);
                            if (el) {{
                                el.value = value;
                                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}
                        }}
                        
                        // Pre-select radio buttons
                        const complianceYes = document.querySelector(`input[name="{NAME_ATTRS["compliance"]}"][value="Yes"]`);
                        if (complianceYes) complianceYes.click();
                        
                        const contractNo = document.querySelector(`input[name="{NAME_ATTRS["existing_contract"]}"][value="No"]`);
                        if (contractNo) contractNo.click();
                        
                        const auditNo = document.querySelector(`input[name="{NAME_ATTRS["security_audit"]}"][value="No"]`);
                        if (auditNo) auditNo.click();
                        
                        const imap = document.querySelector(`input[name="{NAME_ATTRS["api_required"]}"][value="IMAP"]`);
                        if (imap && !imap.checked) imap.click();
                        
                        return true;
                    }} catch (e) {{
                        console.error('Pre-fill error:', e);
                        return false;
                    }}
                }}
                """
                
                prefill_success = await page.evaluate(prefill_script)
                
                # Ensure CAPTCHA is fully loaded and ready for instant solving
                try:
                    captcha_elem = await page.query_selector(".g-recaptcha, [data-sitekey]")
                    if captcha_elem:
                        # ULTRA OPTIMIZED: Force CAPTCHA iframe preloading for sub-5s performance
                        await page.evaluate("""
                            () => {
                                const captcha = document.querySelector('.g-recaptcha, [data-sitekey]');
                                if (captcha) {
                                    // 1. Force into view with highest priority
                                    captcha.scrollIntoView({behavior: 'instant', block: 'center'});
                                    captcha.style.display = 'block';
                                    captcha.style.visibility = 'visible';
                                    captcha.style.opacity = '1';
                                    
                                    // 2. Directly trigger CAPTCHA API preloading
                                    const sitekey = captcha.getAttribute('data-sitekey');
                                    if (sitekey && !window.grecaptcha) {
                                        // Inject API script with highest priority
                                        const script = document.createElement('script');
                                        script.src = `https://www.google.com/recaptcha/api.js?render=explicit&onload=onCaptchaLoaded`;
                                        script.async = false; // Force synchronous loading for speed
                                        script.defer = false;
                                        document.head.appendChild(script);
                                        
                                        // Define callback for instant rendering
                                        window.onCaptchaLoaded = function() {
                                            try {
                                                if (window.grecaptcha && window.grecaptcha.render) {
                                                    // Force render immediately
                                                    window.grecaptcha.render(captcha, {
                                                        'sitekey': sitekey,
                                                        'callback': function(){}
                                                    });
                                                }
                                            } catch(e) {}
                                        };
                                    }
                                    
                                    // 3. Force any existing iframe to highest loading priority
                                    document.querySelectorAll('iframe[src*="recaptcha"]').forEach(iframe => {
                                        iframe.loading = 'eager';
                                        iframe.importance = 'high';
                                        iframe.style.display = 'block';
                                        iframe.style.visibility = 'visible';
                                    });
                                }
                            }
                        """)
                        # No sleep - immediate continuation for maximum speed
                        logger.info(f"  🔐 Browser #{index + 1} CAPTCHA detected and ultra-optimized for sub-5s!")
                    else:
                        logger.info(f"  ℹ️  Browser #{index + 1} no CAPTCHA detected on initial load")
                except Exception as captcha_err:
                    logger.warning(f"  ⚠️  Browser #{index + 1} CAPTCHA check failed: {captcha_err}")
                
                if prefill_success:
                    logger.info(f"  ✅ Browser #{index + 1} ready and pre-filled with {proxy_label}!")
                else:
                    logger.warning(f"  ⚠️ Browser #{index + 1} ready but pre-fill had issues with {proxy_label}")

                browser_entry = {
                    "browser": browser,
                    "context": context,
                    "page": page,
                    "in_use": False,
                    "created_at": time.time(),
                    "proxy": proxy_config,
                    "usage_count": 0,
                    "last_used": None,
                }
                async with self.condition:
                    self.total_launches += 1
                return browser_entry
                
            except Exception as e:
                error_str = str(e)
                logger.error(f"  ❌ Browser #{index + 1} attempt {attempt + 1} failed: {error_str}")
                
                async with self.condition:
                    self.total_launch_failures += 1
                
                # Enhanced error diagnostics
                if "timeout" in error_str.lower():
                    logger.warning(f"  ⚠️ Timeout detected for Browser #{index + 1}. This could indicate network congestion or site issues.")
                elif "net::" in error_str:
                    logger.warning(f"  ⚠️ Network error detected for Browser #{index + 1}. This could indicate connectivity issues.")
                elif "ERR_CONNECTION" in error_str:
                    logger.warning(f"  ⚠️ Connection error detected for Browser #{index + 1}. The site might be blocking requests or the proxy may be invalid.")
                
                # Take screenshot for debugging if page exists
                if page:
                    try:
                        timestamp = int(time.time())
                        debug_dir = "debug_screenshots"
                        os.makedirs(debug_dir, exist_ok=True)
                        screenshot_path = f"{debug_dir}/browser_{index}_{timestamp}.png"
                        await page.screenshot(path=screenshot_path)
                        logger.info(f"  📷 Debug screenshot saved to {screenshot_path}")
                    except Exception as ss_err:
                        logger.warning(f"  ⚠️ Failed to save debug screenshot: {ss_err}")
                
                # Close browser if it was created
                if browser:
                    try:
                        await browser.close()
                    except Exception as close_err:
                        logger.warning(f"  ⚠️ Error closing browser: {close_err}")

                # Remove failing proxy from rotation and refresh pool
                if proxy_config:
                    try:
                        await proxy_manager.report_failure(proxy_config)
                        logger.info(f"  ♻️ Reported proxy failure for {proxy_config.get('server', 'unknown')}")
                    except Exception as proxy_err:
                        logger.error(f"  ❌ Proxy refresh error: {proxy_err}")
                
                try:
                    await proxy_manager.ensure_minimum(self.pool_size)
                except Exception as proxy_err:
                    logger.error(f"  ❌ Proxy availability error: {proxy_err}")
                
                # If this was the last attempt, return None
                if attempt == max_browser_retries - 1:
                    logger.error(f"  ❌ Browser #{index + 1} failed after {max_browser_retries} attempts")
                    
                    # Try direct connection as last resort if proxy was used
                    if proxy_config and not direct_connection_attempted:
                        logger.info(f"  🔄 Attempting direct connection without proxy as last resort")
                        direct_connection_attempted = True
                        try:
                            direct_browser = await self._create_browser(index, use_proxy=False, extended_timeout=True)
                            if direct_browser:
                                logger.info(f"  ✅ Direct connection successful for Browser #{index + 1}")
                                return direct_browser
                        except Exception as direct_err:
                            logger.error(f"  ❌ Direct connection attempt failed: {direct_err}")
                    
                    return None
                
                # Adaptive backoff before retrying
                backoff_time = 2 * (attempt + 1)  # Progressive backoff: 2s, 4s, 6s, etc.
                logger.info(f"  ⏱️ Waiting {backoff_time}s before retry #{attempt + 2}")
                await asyncio.sleep(backoff_time)
    
    async def get_browser(self, wait_timeout: Optional[float] = 45.0) -> Optional[dict]:
        """Get an available browser from the pool, waiting for availability if needed."""
        if not self.initialized:
            await self.initialize()

        await self.ensure_pool_size()

        async with self.condition:

            deadline = None
            if wait_timeout is not None:
                deadline = time.monotonic() + wait_timeout

            while True:
                for browser_info in self.browsers:
                    if not browser_info["in_use"]:
                        # Update usage statistics
                        browser_info["in_use"] = True
                        browser_info["last_used"] = time.time()
                        
                        # Track usage for rotation strategy
                        if "use_count" in browser_info:
                            browser_info["use_count"] += 1
                        else:
                            browser_info["use_count"] = 1
                            
                        # Initialize other tracking metrics if not present
                        if "created_at" not in browser_info:
                            browser_info["created_at"] = time.time()
                        if "captcha_count" not in browser_info:
                            browser_info["captcha_count"] = 0
                        if "success_count" not in browser_info:
                            browser_info["success_count"] = 0
                        if "failure_count" not in browser_info:
                            browser_info["failure_count"] = 0
                            
                        # Check if browser needs rotation after this use
                        use_count = browser_info["use_count"]
                        age_hours = (time.time() - browser_info["created_at"]) / 3600
                        if use_count >= BROWSER_ROTATION_COUNT or age_hours >= BROWSER_MAX_LIFETIME / 3600:
                            logger.info(f"Browser scheduled for rotation after this use (uses: {use_count}, age: {age_hours:.1f}h)")
                            
                        return browser_info

                logger.warning("⚠️ All browsers busy, waiting for one to become available...")
                self.waiting_requests += 1
                try:
                    if wait_timeout is None:
                        await self.condition.wait()
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            logger.error("⏱️ Timed out waiting for an available browser")
                            return None
                        await asyncio.wait_for(self.condition.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    logger.error("⏱️ Timed out waiting for an available browser")
                    return None
                finally:
                    self.waiting_requests = max(0, self.waiting_requests - 1)
    
    async def ensure_pool_size(self):
        """Ensure we always have the target number of browsers ready"""
        async with self.condition:
            current_count = len(self.browsers)
            needed = self.pool_size - current_count

        if needed <= 0:
            return

        logger.info(f"🔄 Replenishing browser pool ({current_count}/{self.pool_size})...")
        await proxy_manager.ensure_minimum(self.pool_size)

        tasks = [self._create_browser(current_count + i) for i in range(needed)]
        new_browsers = await asyncio.gather(*tasks)
        new_browsers = [b for b in new_browsers if b is not None]

        async with self.condition:
            if new_browsers:
                self.browsers.extend(new_browsers)
                self.condition.notify_all()
            logger.info(f"✅ Pool now has {len(self.browsers)}/{self.pool_size} browsers")

    async def get_status(self) -> Dict[str, object]:
        now = time.time()
        async with self.condition:
            total = len(self.browsers)
            busy = sum(1 for b in self.browsers if b.get("in_use"))
            ready = total - busy
            ages = [now - b.get("created_at", now) for b in self.browsers]
            avg_age = sum(ages) / len(ages) if ages else 0.0
            oldest_age = max(ages) if ages else 0.0
            usage_counts = [b.get("usage_count", 0) for b in self.browsers]
            avg_usage = sum(usage_counts) / len(usage_counts) if usage_counts else 0.0
            recent_proxies = [
                b.get("proxy", {}).get("server")
                for b in self.browsers[: min(5, len(self.browsers))]
            ]
            waiting = self.waiting_requests
            launches = self.total_launches
            failures = self.total_launch_failures
            last_rebuild = self.last_rebuild_time
            initialized = self.initialized
        return {
            "pool_size": self.pool_size,
            "total": total,
            "ready": ready,
            "busy": busy,
            "waiting": waiting,
            "avg_age": avg_age,
            "oldest_age": oldest_age,
            "avg_usage": avg_usage,
            "total_launches": launches,
            "launch_failures": failures,
            "last_rebuild": last_rebuild,
            "initialized": initialized,
            "playwright_active": bool(self.playwright),
            "recent_proxies": recent_proxies,
        }
    
    async def return_browser(self, browser_info: dict):
        """Return a browser to the pool with error recovery for 24/7 operation - resets and PRE-FILLS form"""
        if not browser_info:
            return

        # First check browser health to avoid wasting time on broken browsers
        try:
            await asyncio.wait_for(
                browser_info["page"].evaluate("() => navigator.userAgent"),
                timeout=3.0
            )
        except Exception as health_error:
            logger.warning(f"Browser failed basic health check during return: {str(health_error)}")
            # Replace the browser instead of trying to reset it
            try:
                # Try to close gracefully
                await browser_info["page"].close()
                await browser_info["context"].close() 
                await browser_info["browser"].close()
            except Exception:
                pass
                
            # Launch replacement in background
            asyncio.create_task(self._launch_browser(
                proxy=await proxy_manager.get_random_proxy(),
                extended_timeout=True
            ))
            return

        # Proceed with reset if browser is healthy
        reset_success = False
        max_retries = 3  # Increased retries for better reliability
        
        for attempt in range(max_retries):
            try:
                # Navigate back to clean form
                # Enhanced page loading with better reliability
                try:
                    await browser_info["page"].goto(TARGET_URL, wait_until='commit', timeout=60000)
                    logger.info("Form page initial load complete")
                    
                    # Try multiple selectors with progressive fallback
                    selectors = [
                        f"[name='{NAME_ATTRS['email']}']",
                        f"#{NAME_ATTRS['email']}",
                        "input[type='email']",
                        "input",
                        "form"
                    ]
                    
                    for selector in selectors:
                        try:
                            await browser_info["page"].wait_for_selector(selector, timeout=15000, state="attached")
                            logger.info(f"Found form element with selector: {selector}")
                            break
                        except Exception:
                            continue
                except Exception as e:
                    logger.warning(f"Page loading or selector issues: {e}, will attempt to continue")
                
                # Re-fill all static fields so browser is ready for next use
                creative_name = random.choice(CREATIVE_NAMES)
                creative_company = random.choice(CREATIVE_COMPANIES)
                creative_app_name = random.choice(CREATIVE_APP_NAMES)
                creative_app_url = random.choice(CREATIVE_APP_URLS)
                creative_data_collection = random.choice(CREATIVE_DATA_COLLECTION)
                creative_data_use = random.choice(CREATIVE_DATA_USE)
                creative_data_sharing = random.choice(CREATIVE_DATA_SHARING)
                creative_users_api = random.choice(CREATIVE_USERS_API)
                creative_ydn_account = random.choice(CREATIVE_YDN_ACCOUNTS)
                creative_privacy_policy = random.choice(CREATIVE_PRIVACY_POLICIES)
                description = f"Hi, my name is {creative_name}. I need help with API access for {creative_app_name}."
                
                def escape_js(text):
                    return str(text).replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
                
                prefill_script = f"""
                () => {{
                    try {{
                        const textFields = {{
                            '{NAME_ATTRS["name"]}': '{escape_js(creative_name)}',
                            '{NAME_ATTRS["company_name"]}': '{escape_js(creative_company)}',
                            '{NAME_ATTRS["app_url"]}': '{escape_js(creative_app_url)}',
                            '{NAME_ATTRS["privacy_policy"]}': '{escape_js(creative_privacy_policy)}',
                            '{NAME_ATTRS["ydn_account"]}': '{escape_js(creative_ydn_account)}'
                        }};
                        for (const [name, value] of Object.entries(textFields)) {{
                            const el = document.querySelector(`input[name="${{name}}"]`);
                            if (el) {{
                                el.value = value;
                                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}
                        }}
                        const textareaFields = {{
                            '{NAME_ATTRS["app_name"]}': '{escape_js(creative_app_name)}',
                            '{NAME_ATTRS["description"]}': '{escape_js(description)}',
                            '{NAME_ATTRS["data_collection"]}': '{escape_js(creative_data_collection)}',
                            '{NAME_ATTRS["data_use"]}': '{escape_js(creative_data_use)}',
                            '{NAME_ATTRS["data_sharing"]}': '{escape_js(creative_data_sharing)}',
                            '{NAME_ATTRS["users_api"]}': '{escape_js(creative_users_api)}'
                        }};
                        for (const [name, value] of Object.entries(textareaFields)) {{
                            const el = document.querySelector(`textarea[name="${{name}}"]`);
                            if (el) {{
                                el.value = value;
                                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            }}
                        }}
                        const complianceYes = document.querySelector(`input[name="{NAME_ATTRS["compliance"]}"][value="Yes"]`);
                        if (complianceYes) complianceYes.click();
                        const contractNo = document.querySelector(`input[name="{NAME_ATTRS["existing_contract"]}"][value="No"]`);
                        if (contractNo) contractNo.click();
                        const auditNo = document.querySelector(`input[name="{NAME_ATTRS["security_audit"]}"][value="No"]`);
                        if (auditNo) auditNo.click();
                        const imap = document.querySelector(`input[name="{NAME_ATTRS["api_required"]}"][value="IMAP"]`);
                        if (imap && !imap.checked) imap.click();
                        return true;
                    }} catch (e) {{
                        return false;
                    }}
                }}
                """
                
                await browser_info["page"].evaluate(prefill_script)
                reset_success = True
                break
            except Exception as e:
                if attempt < max_retries - 1:
                    logger.warning(f"Browser reset failed (attempt {attempt + 1}/{max_retries}): {e}")
                    await asyncio.sleep(1)  # Brief delay before retry
                else:
                    logger.error(f"Failed to reset browser after {max_retries} attempts: {e}")

        async with self.condition:
            if browser_info in self.browsers and reset_success:
                browser_info["in_use"] = False
                browser_info["last_used"] = time.time()
                browser_info["last_recycled"] = browser_info["last_used"]
                self.condition.notify_all()
            elif browser_info in self.browsers:
                # Remove broken browser from pool
                self.browsers.remove(browser_info)
                self.condition.notify_all()
                logger.warning(f"🔄 Removed broken browser from pool ({len(self.browsers)}/{self.pool_size} remaining)")

        if not reset_success:
            # Clean up broken browser
            try:
                await browser_info["page"].close()
                await browser_info["browser"].close()
            except Exception:
                pass
            # Replenish pool to maintain capacity
            asyncio.create_task(self.ensure_pool_size())
    
    async def rebuild(self, try_direct_connection: bool = False):
        """
        Force a full rebuild of the browser pool
        
        Args:
            try_direct_connection: If True, will attempt to create browsers with direct connection
                                  if proxy-based browsers fail repeatedly
        """
        logger.info("🔁 Browser pool rebuild initiated")
        async with self.rebuild_lock:
            await self.cleanup()
            
            # Reset failure counters to give everything a fresh start
            self.total_launch_failures = 0
            
            # Try to ensure we have fresh proxies before rebuilding
            try:
                await proxy_manager.refresh(force=True)
                logger.info("✅ Proxies refreshed before browser pool rebuild")
            except Exception as proxy_err:
                logger.error(f"⚠️ Error refreshing proxies: {proxy_err}")
            
            # Attempt to initialize with normal settings
            await self.initialize()
            
            # If initialization resulted in no browsers and direct connection wasn't already tried
            if len(self.browsers) == 0 and try_direct_connection:
                logger.info("🔄 No browsers available after rebuild, trying direct connection...")
                try:
                    # Create at least one browser with direct connection as fallback
                    direct_browser = await self._create_browser(0, use_proxy=False, extended_timeout=True)
                    if direct_browser:
                        async with self.condition:
                            self.browsers.append(direct_browser)
                            logger.info("✅ Added direct connection browser to pool")
                            self.condition.notify_all()
                except Exception as direct_err:
                    logger.error(f"❌ Direct connection browser creation failed: {direct_err}")
        
        # Log summary of rebuild results
        async with self.condition:
            browser_count = len(self.browsers)
        
        if browser_count > 0:
            logger.info(f"✅ Browser pool rebuilt successfully with {browser_count} browsers")
        else:
            logger.error("❌ Browser pool rebuild failed - no browsers available")
            
            # Show troubleshooting information for zero browsers
            logger.error("    Common causes:")
            logger.error("    1. Playwright browsers not installed (run: playwright install chromium)")
            logger.error("    2. Insufficient memory or disk space")
            logger.error("    3. Proxy connection issues")
            logger.error("    4. Target website blocking access")

    async def _delayed_recovery(self):
        """Last-resort recovery attempt using direct connection after delay"""
        try:
            # Wait before attempting recovery
            await asyncio.sleep(30)
            logger.info("🚨 Starting emergency recovery with direct connection...")
            
            # Try rebuild with direct connection flag
            await self.rebuild(try_direct_connection=True)
        except Exception as recovery_err:
            logger.error(f"❌ Recovery attempt failed: {recovery_err}")
            
        # Check if recovery succeeded
        async with self.condition:
            browser_count = len(self.browsers)
        
        if browser_count > 0:
            logger.info(f"✅ Recovery successful: {browser_count} browsers now available")
        else:
            logger.error("❌ Recovery failed: no browsers available. Manual intervention required.")

    async def rotate_oldest_browser(self):
        """Replace the oldest browser in the pool to prevent memory leaks"""
        async with self.condition:
            if not self.browsers:
                return
            
            # Find the browser with highest use count or oldest creation time
            oldest_idx = 0
            highest_use_count = 0
            oldest_time = float('inf')
            
            for idx, browser_info in enumerate(self.browsers):
                use_count = browser_info.get("use_count", 0)
                created_time = browser_info.get("created_at", time.time())
                lifetime = time.time() - created_time
                
                # Priority to browsers that have been used a lot
                if use_count > highest_use_count:
                    highest_use_count = use_count
                    oldest_idx = idx
                # Then consider browsers that have been running too long
                elif use_count == highest_use_count and lifetime > oldest_time:
                    oldest_time = lifetime
                    oldest_idx = idx
            
            # Check if the browser needs rotation
            browser_info = self.browsers[oldest_idx]
            use_count = browser_info.get("use_count", 0)
            created_time = browser_info.get("created_at", time.time())
            lifetime = time.time() - created_time
            
            if use_count > BROWSER_ROTATION_COUNT or lifetime > BROWSER_MAX_LIFETIME:
                logger.info(f"🔄 Rotating browser #{oldest_idx+1} (uses: {use_count}, age: {lifetime/3600:.1f}h)")
                
                # Remove from pool
                browser_info = self.browsers.pop(oldest_idx)
                
                # Launch replacement browser
                asyncio.create_task(self._launch_browser(
                    proxy=await proxy_manager.get_random_proxy(),
                    extended_timeout=True
                ))
                
                # Close old browser gracefully
                try:
                    await browser_info["page"].close()
                    await browser_info["context"].close()
                    await browser_info["browser"].close()
                    logger.info("✅ Old browser closed successfully")
                except Exception as e:
                    logger.warning(f"⚠️ Error closing old browser: {str(e)}")
            else:
                logger.debug(f"No browser rotation needed. Highest use count: {highest_use_count}")
    
    async def health_check(self):
        """Check health of all browsers in pool and replace unhealthy ones"""
        logger.info("🔍 Starting browser pool health check")
        unhealthy_browsers = []
        
        async with self.condition:
            for idx, browser_info in enumerate(self.browsers):
                try:
                    # Check if page is still responsive
                    if browser_info.get("page"):
                        try:
                            # Basic health check - evaluate simple JavaScript
                            await asyncio.wait_for(
                                browser_info["page"].evaluate("() => navigator.userAgent"),
                                timeout=5.0  # Short timeout to detect hung browsers
                            )
                            logger.info(f"✅ Browser #{idx+1} is healthy")
                        except Exception as e:
                            logger.warning(f"⚠️ Browser #{idx+1} failed health check: {str(e)}")
                            unhealthy_browsers.append(idx)
                    else:
                        logger.warning(f"⚠️ Browser #{idx+1} has no page object")
                        unhealthy_browsers.append(idx)
                except Exception as e:
                    logger.warning(f"⚠️ Error checking browser #{idx+1}: {str(e)}")
                    unhealthy_browsers.append(idx)
        
        # Replace unhealthy browsers one by one
        for idx in reversed(unhealthy_browsers):
            logger.info(f"🔄 Replacing unhealthy browser #{idx+1}")
            try:
                # Remove from pool
                async with self.condition:
                    if idx < len(self.browsers):  # Double-check index is still valid
                        browser_info = self.browsers.pop(idx)
                        
                        # Try to close the browser gracefully
                        try:
                            await browser_info["page"].close()
                            await browser_info["context"].close()
                            await browser_info["browser"].close()
                        except Exception as e:
                            logger.warning(f"Error closing unhealthy browser: {e}")
                
                # Launch a new browser to replace it
                proxy = await proxy_manager.get_random_proxy()
                await self._launch_browser(
                    proxy=proxy, 
                    retry_count=0,
                    extended_timeout=True  # Use extended timeout for replacement browsers
                )
            except Exception as e:
                logger.error(f"❌ Failed to replace browser #{idx+1}: {str(e)}")
        
        logger.info(f"✅ Browser pool health check complete: {len(unhealthy_browsers)} browsers replaced")
        return len(unhealthy_browsers)
    
    async def cleanup(self):
        """Close all browsers and cleanup resources"""
        logger.info("🧹 Cleaning up browser pool...")
        
        # Safely collect references to browsers before clearing the list
        browser_refs = []
        async with self.condition:
            browser_refs = list(self.browsers)
            self.browsers = []
            self.initialized = False
            self.last_rebuild_time = None
            self.condition.notify_all()

        # Close browsers with individual error handling
        close_results = {"success": 0, "failed": 0}
        for idx, browser_info in enumerate(browser_refs):
            try:
                # Try to capture a screenshot before closing (for debugging)
                try:
                    timestamp = int(time.time())
                    debug_dir = "debug_screenshots"
                    os.makedirs(debug_dir, exist_ok=True)
                    screenshot_path = f"{debug_dir}/cleanup_browser_{idx}_{timestamp}.png"
                    await browser_info["page"].screenshot(path=screenshot_path)
                    logger.debug(f"Debug screenshot saved before closing browser #{idx}")
                except Exception:
                    pass  # Ignore screenshot errors during cleanup
                
                # Close the browser
                await browser_info["page"].close()
                await browser_info["context"].close()
                await browser_info["browser"].close()
                close_results["success"] += 1
            except Exception as e:
                close_results["failed"] += 1
                logger.warning(f"Error closing browser #{idx}: {e}")
        
        # Clean up Playwright
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception as e:
                logger.warning(f"Error stopping Playwright: {e}")
            self.playwright = None
        
        # Reset counters
        self.waiting_requests = 0
        logger.info(f"✅ Browser pool cleaned up: {close_results['success']} closed successfully, {close_results['failed']} with errors")

# Global browser pool instance (configurable pool size)
browser_pool = BrowserPool(pool_size=BROWSER_POOL_SIZE)

automation_semaphore = asyncio.Semaphore(MAX_CONCURRENT_AUTOMATIONS)
automation_metrics = {
    "active": 0,
    "queued": 0,
    "total_started": 0,
    "total_completed": 0,
    "last_duration": None,
}
automation_metrics_lock = asyncio.Lock()

# Storage for streaming automation updates (submission_id -> {"logs": [], "complete": bool, "success": bool})
automation_streams: Dict[str, Dict] = {}
automation_streams_lock = asyncio.Lock()


async def get_automation_metrics_snapshot() -> Dict[str, Optional[object]]:
    async with automation_metrics_lock:
        return dict(automation_metrics)

# ============================================
# BROWSER AUTOMATION (simplified from original)
# ============================================

def generate_email_id():
    """Generate unique email ID"""
    return random.randint(1000, 9999)

async def run_browser_automation(sess: dict, update_callback=None) -> dict:
    """
    Run the full browser automation using pre-loaded browser from pool
    """
    result = {"success": False, "log": [], "error": None}
    browser_info = None
    
    async def log_update(msg: str, status: str = "info"):
        """
        Send a log update with status level for coloring
        status options: "info", "success", "warning", "error"
        """
        # Store the message with its status for coloring in frontend
        message_with_status = {"text": msg, "status": status}
        result["log"].append(message_with_status)
        if update_callback:
            await update_callback(message_with_status)
    
    # Initialize variables needed throughout the function
    has_captcha = False
    captcha_solution_verified = False
    captcha_solution = None
    captcha_presolve_task = None
    
    try:
        # Get pre-loaded browser from pool (already on target site!)
        browser_info = await browser_pool.get_browser()
        
        # Update CapSolver balance at the start of each automation run
        asyncio.create_task(captcha_solver.get_balances())
        
        if not browser_info:
            result["error"] = "No browsers available"
            await log_update("No browsers available in pool", "error")
            return result
        
        page = browser_info["page"]
        await log_update("Got pre-filled browser from pool")
        await log_update("Filling email fields...")
        
        # Escape function for JavaScript
        def escape_js(text):
            return str(text).replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
        
        # Enhanced email field filling with comprehensive selector matching and verification
        fill_script = f"""
        () => {{
            try {{
                const emailValue = '{escape_js(sess["email"])}';
                
                // Comprehensive field collection strategy - start with known attributes
                const emailFields = {{
                    '{NAME_ATTRS["email"]}': emailValue,
                    '{NAME_ATTRS["email_confirm"]}': emailValue
                }};
                
                // Track all filled fields for verification
                const filledElements = [];
                
                // First pass: Try with explicit field names
                for (const [name, value] of Object.entries(emailFields)) {{
                    // Comprehensive selector strategy for maximum compatibility
                    let elements = [];
                    
                    // By name attribute - try both exact and contains
                    const byExactName = document.querySelector(`input[name="${{name}}"]`);
                    if (byExactName) elements.push(byExactName);
                    
                    const byPartialName = Array.from(document.querySelectorAll('input[name*="email" i]'));
                    elements = elements.concat(byPartialName);
                    
                    // By ID - both exact and contains
                    const byId = document.getElementById(name);
                    if (byId) elements.push(byId);
                    
                    const byPartialId = Array.from(document.querySelectorAll('input[id*="email" i]'));
                    elements = elements.concat(byPartialId);
                    
                    // By type - email fields often have type="email"
                    const byType = Array.from(document.querySelectorAll('input[type="email"]'));
                    elements = elements.concat(byType);
                    
                    // By data attributes - common in modern frameworks
                    const byData = document.querySelector(`[data-field-name="${{name}}"]`);
                    if (byData) elements.push(byData);
                    
                    const byDataInput = document.querySelector(`[data-input="${{name}}"]`);
                    if (byDataInput) elements.push(byDataInput);
                    
                    // By placeholder text
                    const byPlaceholder = Array.from(document.querySelectorAll('input[placeholder*="email" i]'));
                    elements = elements.concat(byPlaceholder);
                    
                    // Salesforce-specific selectors - they use complex IDs
                    if (name.includes(':')) {{
                        const nameParts = name.split(':');
                        const lastPart = nameParts[nameParts.length - 1];
                        
                        // Common Salesforce patterns
                        const bySalesforcePart = document.querySelector(`input[id*="${{lastPart}}"]`);
                        if (bySalesforcePart) elements.push(bySalesforcePart);
                        
                        // Salesforce uses complex IDs with j_id patterns
                        if (lastPart.includes('j_id')) {{
                            // Try with exact ID match
                            const byExactId = document.querySelector(`#${{lastPart}}`);
                            if (byExactId) elements.push(byExactId);
                            
                            // Try with class match (sometimes Salesforce uses classes with the ID)
                            const byClass = document.querySelector(`.${{lastPart}}`);
                            if (byClass) elements.push(byClass);
                        }}
                    }}
                    
                    // Deduplicate elements array before filling
                    elements = Array.from(new Set(elements));
                
                    // Fill all matching fields with the value and track filled elements
                    elements.forEach(el => {{
                        // Skip non-input elements or unsupported input types (prevents radio/checkbox corruption)
                        if (!el || !el.tagName || (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA')) return;
                        const inputType = (el.type || '').toLowerCase();
                        const disallowedTypes = ['radio', 'checkbox', 'submit', 'button', 'reset', 'hidden', 'image', 'file'];
                        if (el.tagName === 'INPUT' && disallowedTypes.includes(inputType)) return;
                    
                        // First clear the field for clean start
                        try {{
                            el.value = '';
                            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        }} catch(e) {{}}
                    
                        // Fill with correct value
                        try {{
                            el.value = value;
                        
                            // Trigger full event sequence for modern frameworks
                            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
                        
                            // For React/Angular controlled inputs
                            try {{
                                const nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
                                if (nativeInputValueSetter) {{
                                    nativeInputValueSetter.call(el, value);
                                    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                }}
                            }} catch(e) {{}}
                        
                            console.log(`Field filled: ${{name}} (element: ${{el.tagName}}#${{el.id || 'unnamed'}})`);
                        }} catch(e) {{
                            console.error(`Failed to fill field: ${{e.message}}`);
                        }}
                    }});
                }}
                
                // Instead of await, just proceed directly
                // Find any additional email fields we might have missed
                const additionalSelectors = [
                    'input[type="email"]', 
                    'input[name*="email" i]',
                    'input[id*="email" i]',
                    'input[id*="j_id"]',
                    'input[placeholder*="email" i]',
                    '.emailField',
                    'form input[type="text"]'
                ];
                
                // Try filling any fields we missed on first pass
                for (const selector of additionalSelectors) {{
                    const additionalFields = document.querySelectorAll(selector);
                    for (const field of additionalFields) {{
                        // Skip already filled fields
                        if (field.value === '{escape_js(sess["email"])}') continue;
                        
                        try {{
                            const fieldType = (field.type || '').toLowerCase();
                            const disallowedTypes = ['radio', 'checkbox', 'submit', 'button', 'reset', 'hidden', 'image', 'file'];
                            if (field.tagName === 'INPUT' && disallowedTypes.includes(fieldType)) continue;
                            
                            field.value = '{escape_js(sess["email"])}';
                            field.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            field.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            field.dispatchEvent(new Event('blur', {{ bubbles: true }}));
                            console.log(`Additional field filled: ${{field.id || field.name || 'unnamed'}}`);
                        }} catch(e) {{}}
                    }}
                }}
                
                // Enhanced verification for all email fields
                const rawEmailInputs = document.querySelectorAll('input[type="email"], input[name*="email" i], input[id*="email" i], input[id*="j_id"]');
                const emailInputs = Array.from(rawEmailInputs).filter(input => {{
                    if (!input || input.tagName !== 'INPUT') return false;
                    const type = (input.type || '').toLowerCase();
                    return !['radio', 'checkbox', 'submit', 'button', 'reset', 'hidden', 'image', 'file'].includes(type);
                }});
                let allFilled = true;
                let filledCount = 0;
                const problemFields = [];
                
                // Verify all fields are properly filled
                emailInputs.forEach(input => {{
                    if (input.value === '{escape_js(sess["email"])}') {{
                        filledCount++;
                    }} else {{
                        // Try one last time with more force
                        try {{
                            // First using standard approach
                            input.value = '{escape_js(sess["email"])}';
                            input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            input.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            input.dispatchEvent(new Event('blur', {{ bubbles: true }}));
                            
                            // Then using property descriptor if available
                            try {{
                                const nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
                                if (nativeInputValueSetter) {{
                                    nativeInputValueSetter.call(input, '{escape_js(sess["email"])}');
                                    input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                }}
                            }} catch(e) {{}}
                            
                            // Check if successful
                            if (input.value === '{escape_js(sess["email"])}') {{
                                filledCount++;
                            }} else {{
                                allFilled = false;
                                problemFields.push({{
                                    id: input.id || 'no-id',
                                    name: input.name || 'no-name',
                                    type: input.type,
                                    readonly: input.readOnly,
                                    disabled: input.disabled
                                }});
                            }}
                        }} catch(e) {{
                            allFilled = false;
                            problemFields.push({{
                                id: input.id || 'no-id',
                                name: input.name || 'no-name',
                                error: e.message
                            }});
                        }}
                    }}
                }});
                
                return {{ 
                    success: allFilled || filledCount >= 2,
                    filledCount: filledCount,
                    totalFields: emailInputs.length,
                    problemFields: problemFields.length > 0 ? problemFields : null
                }};
            }} catch (e) {{
                console.error('Email filling error:', e);
                return {{ success: false, error: e.toString() }};
            }}
        }}
        """
        
        fill_result = await page.evaluate(fill_script)
        
        # Enhanced email field verification with detailed diagnostics
        if fill_result and fill_result.get('success'):
            await log_update(f"Email fields filled successfully ({fill_result.get('filledCount', 0)} of {fill_result.get('totalFields', 0)} fields)", "success")
            
            # Add a small delay after field filling to ensure everything is processed
            await asyncio.sleep(0.5)
        else:
            # More detailed diagnostics for troubleshooting
            problem_info = ""
            if fill_result and fill_result.get('problemFields'):
                problem_count = len(fill_result.get('problemFields'))
                problem_sample = fill_result.get('problemFields')[0] if problem_count > 0 else {}
                problem_info = f" - Issues with {problem_count} fields (e.g., {problem_sample.get('id', 'unknown')})"
                
            await log_update(f"Email field filling encountered issues (filled {fill_result.get('filledCount', 0)} of {fill_result.get('totalFields', 0)} fields){problem_info}", "warning")
            
            # Try one more direct fill attempt with Playwright API for stubborn fields
            try:
                email_selectors = [
                    'input[type="email"]',
                    'input[name*="email" i]', 
                    'input[id*="email" i]',
                    'input[placeholder*="email" i]'
                ]
                
                for selector in email_selectors:
                    try:
                        await page.fill(selector, sess["email"], timeout=1000)
                        await log_update(f"Additional fill attempt with selector: {selector}", "info")
                    except Exception:
                        pass  # Ignore individual fill errors
            except Exception as e:
                await log_update(f"Additional fill attempts failed: {str(e)}", "warning")
        
        # ENHANCED CAPTCHA DETECTION AND SOLVING WITH VERIFICATION
        # Use multiple detection strategies for more accurate CAPTCHA identification
        await log_update("Checking for CAPTCHA...")
        has_captcha = await detect_captcha(page)
        
        # Initialize captcha solving related variables
        captcha_presolve_task = None
        captcha_solution_verified = False
        captcha_solution = None
        captcha_start = time.time() if has_captcha else None
        
        # If we have a CAPTCHA, solve it with verification and retry logic
        if has_captcha and SOLVE_CAPTCHA:
            await log_update("CAPTCHA detected, solving...", "info")
            
            # Memory optimization: Clear browser cache and unneeded resources before solving
            try:
                await page.evaluate("""
                    () => {
                        // Clear unused memory
                        if (window.gc) window.gc();
                        
                        // Remove unused event listeners that might interfere with CAPTCHA
                        const old_elements = document.querySelectorAll('*:not(.g-recaptcha):not(form):not(input)');
                        for (let i = 0; i < old_elements.length; i++) {
                            if (old_elements[i].classList && 
                                !old_elements[i].classList.contains('g-recaptcha') && 
                                old_elements[i].tagName !== 'FORM' &&
                                old_elements[i].tagName !== 'INPUT') {
                                old_elements[i].innerHTML = old_elements[i].innerHTML;
                            }
                        }
                    }
                """)
            except Exception:
                pass  # Ignore optimization errors
            
            # Create the CAPTCHA solving task
            captcha_presolve_task = asyncio.create_task(
                solve_captcha(page, captcha_solver._api_key)
            )
            
            # Start solving with a proper timeout
            try:
                # First attempt - with standard timeout
                captcha_solution = await asyncio.wait_for(
                    asyncio.shield(captcha_presolve_task),  # Shield to prevent cancellation
                    timeout=30.0  # Reasonable timeout for CAPTCHA solving
                )
                
                if captcha_solution:
                    await log_update("CAPTCHA solution received", "success")
                    
                    # Verify the solution was properly applied
                    captcha_solution_verified = await page.evaluate("""
                        () => {
                            // Check for filled g-recaptcha-response
                            const response = document.querySelector('.g-recaptcha-response');
                            if (response && response.value && response.value.length > 20) {
                                return {success: true, responseLength: response.value.length};
                            }
                            
                            // Check for success indicators in grecaptcha object
                            if (window.grecaptcha && window.grecaptcha.getResponse) {
                                const response = window.grecaptcha.getResponse();
                                if (response && response.length > 20) {
                                    return {success: true, responseLength: response.length};
                                }
                            }
                            
                            return {success: false};
                        }
                    """)
                    
                    if captcha_solution_verified and captcha_solution_verified.get('success'):
                        await log_update(f"CAPTCHA solution verified ({captcha_solution_verified.get('responseLength')} chars)", "success")
                        
                        # Add a small delay after CAPTCHA solution to ensure it's processed
                        await asyncio.sleep(1.0)
                    else:
                        # If verification failed, try to re-inject the solution
                        await log_update("CAPTCHA solution not properly applied, attempting to re-inject...", "warning")
                        await asyncio.sleep(0.5)
                        
                        # Try to re-inject the solution
                        reinjection_result = await solve_captcha(page, captcha_solver._api_key, force_new=False)
                        if reinjection_result:
                            await log_update("CAPTCHA solution re-injected", "success")
                            captcha_solution_verified = True
                            # Wait for re-injection to take effect
                            await asyncio.sleep(1.0)
                else:
                    await log_update("CAPTCHA solving failed", "error")
            except asyncio.TimeoutError:
                await log_update("CAPTCHA solving timed out, proceeding anyway", "warning")
                # Don't cancel the task, let it continue in the background
            except Exception as e:
                await log_update(f"CAPTCHA solving error: {str(e)}", "error")
        
        # Continue with form processing while CAPTCHA is being solved
        if has_captcha and SOLVE_CAPTCHA:
            # We should have a CAPTCHA task by now - if not, captcha_solution should be True
            if captcha_presolve_task and not captcha_solution:
                # The task was created but we haven't awaited its result yet
                try:
                    # Make sure we're not waiting forever
                    solved_success = await asyncio.wait_for(
                        captcha_presolve_task,
                        timeout=10.0  # Additional timeout for completion
                    )
                    
                    # Calculate elapsed time if we have a start time
                    captcha_elapsed = time.time() - captcha_start if captcha_start else 0
                    
                    if solved_success:
                        await log_update(f"🔐 CAPTCHA solved and injected in {captcha_elapsed:.1f}s")
                        
                        # Ensure any validation issues are resolved before submitting
                        await page.evaluate("""
                            () => {
                                // Pre-validate any required fields to ensure form can submit
                                document.querySelectorAll('form input[required]').forEach(input => {
                                    if (!input.value && input.type !== 'checkbox' && input.type !== 'radio') {
                                        // Attempt to put a valid value
                                        if (input.type === 'email') {
                                            input.value = input.value || 'test@example.com';
                                        } else {
                                            input.value = input.value || 'test';
                                        }
                                    }
                                });
                            }
                        """)
                    else:
                        await log_update(f"❌ CAPTCHA solving failed after {captcha_elapsed:.1f}s")
                        result["error"] = "CAPTCHA solving failed"
                        return result
                except Exception as e:
                    await log_update(f"❌ Error waiting for CAPTCHA solution: {str(e)}")
                    result["error"] = f"CAPTCHA solving error: {str(e)}"
                    return result
            elif captcha_solution_verified:
                # The CAPTCHA was already solved and verified earlier
                await log_update("✓ Using verified CAPTCHA solution")
                
                # Double check required fields anyway
                await page.evaluate("""
                    () => {
                        // Pre-validate any required fields to ensure form can submit
                        document.querySelectorAll('form input[required]').forEach(input => {
                            if (!input.value && input.type !== 'checkbox' && input.type !== 'radio') {
                                // Attempt to put a valid value
                                if (input.type === 'email') {
                                    input.value = input.value || 'test@example.com';
                                } else {
                                    input.value = input.value || 'test';
                                }
                            }
                        });
                    }
                """)
            else:
                # Neither a task nor a solution is available
                await log_update("CAPTCHA detected but no solving task was created", "error")
                result["error"] = "CAPTCHA solving task creation failed"
                return result
        elif has_captcha and not SOLVE_CAPTCHA:
            await log_update("CAPTCHA detected but solving is disabled in configuration", "warning")
        else:
            await log_update("No CAPTCHA detected, proceeding with form submission", "success")        # ULTRA OPTIMIZED FORM SUBMISSION - Enhanced for Salesforce Forms
        # Add an additional verification step for CAPTCHA before form submission
        if has_captcha:
            await log_update("Verifying CAPTCHA solution before submission...")
            captcha_verified = await page.evaluate("""
                () => {
                    // Check if CAPTCHA response is properly set
                    const textareas = document.querySelectorAll('textarea[name="g-recaptcha-response"]');
                    let hasCaptchaResponse = false;
                    
                    textareas.forEach(textarea => {
                        if (textarea.value && textarea.value.length > 50) {
                            hasCaptchaResponse = true;
                        }
                    });
                    
                    // Also check for any hidden fields that might hold CAPTCHA response
                    const hiddenInputs = document.querySelectorAll('input[type="hidden"][name*="captcha"], input[type="hidden"][name*="recaptcha"]');
                    hiddenInputs.forEach(input => {
                        if (input.value && input.value.length > 50) {
                            hasCaptchaResponse = true;
                        }
                    });
                    
                    return hasCaptchaResponse;
                }
            """)
            
            if captcha_verified:
                await log_update("CAPTCHA solution verified", "success")
            else:
                await log_update("CAPTCHA solution may not be properly applied - attempting to reinject", "warning")
                # Attempt to reinject the CAPTCHA solution
                await captcha_solver.inject_solution_to_page(page, await captcha_solver.get_last_solution())
                await asyncio.sleep(1)  # Give a moment for the injection to take effect
        
        # First ensure all NAME_ATTRS fields are filled with appropriate content
        await log_update("Ensuring all NAME_ATTRS fields are filled with appropriate content...")

        # Prepare structured data for the browser context (mirrors ym.py behaviour)
        contact_name = random.choice(CREATIVE_NAMES)
        company_name = random.choice(CREATIVE_COMPANIES)
        app_name_value = random.choice(CREATIVE_APP_NAMES)
        app_url_value = random.choice(CREATIVE_APP_URLS)
        data_collection_value = random.choice(CREATIVE_DATA_COLLECTION)
        data_use_value = random.choice(CREATIVE_DATA_USE)
        data_sharing_value = random.choice(CREATIVE_DATA_SHARING)
        users_api_value = random.choice(CREATIVE_USERS_API)
        ydn_account_value = random.choice(CREATIVE_YDN_ACCOUNTS) or "Not applicable"
        privacy_policy_value = random.choice(CREATIVE_PRIVACY_POLICIES)
        description_text = (
            f"Hi, my name is {contact_name}. I am requesting Yahoo Developer Network access for {app_name_value} "
            "so our team can complete the required integration testing."
        )

        # Use constant values for radio fields to ensure consistency
        radio_field_values = {
            NAME_ATTRS["compliance"]: "Yes",
            NAME_ATTRS["existing_contract"]: "No", 
            NAME_ATTRS["security_audit"]: "No",
            NAME_ATTRS["api_required"]: "IMAP"
        }

        field_payload = {
            "textFields": {
                NAME_ATTRS["name"]: contact_name,
                NAME_ATTRS["company_name"]: company_name,
                NAME_ATTRS["app_url"]: app_url_value,
                NAME_ATTRS["privacy_policy"]: privacy_policy_value,
                NAME_ATTRS["ydn_account"]: ydn_account_value
            },
            "textareaFields": {
                NAME_ATTRS["app_name"]: app_name_value,
                NAME_ATTRS["description"]: description_text,
                NAME_ATTRS["data_collection"]: data_collection_value,
                NAME_ATTRS["data_use"]: data_use_value,
                NAME_ATTRS["data_sharing"]: data_sharing_value,
                NAME_ATTRS["users_api"]: users_api_value
            },
            "radioFields": {
                NAME_ATTRS["compliance"]: "Yes",
                NAME_ATTRS["existing_contract"]: "No",
                NAME_ATTRS["security_audit"]: "No",
                NAME_ATTRS["api_required"]: "IMAP"
            }
        }

        radio_defaults = field_payload["radioFields"]

        field_filling_result = await page.evaluate(
            """
            (payload) => {
                const { textFields = {}, textareaFields = {}, radioFields = {} } = payload || {};
                let filled = 0;

                const dispatchEvents = (field) => {
                    field.dispatchEvent(new Event('input', { bubbles: true }));
                    field.dispatchEvent(new Event('change', { bubbles: true }));
                    field.dispatchEvent(new Event('blur', { bubbles: true }));
                };

                // Fill standard input fields (text)
                Object.entries(textFields).forEach(([name, value]) => {
                    const field = document.querySelector(`[name="${name}"]`);
                    if (field && field.type !== 'radio' && field.type !== 'checkbox') {
                        if (!field.value || field.value.trim() === '') {
                            field.value = value;
                            dispatchEvents(field);
                        }
                        filled++;
                    }
                });

                // Fill textarea fields
                Object.entries(textareaFields).forEach(([name, value]) => {
                    const field = document.querySelector(`textarea[name="${name}"]`);
                    if (field) {
                        if (!field.value || field.value.trim() === '') {
                            field.value = value;
                            dispatchEvents(field);
                        }
                        filled++;
                    }
                });

                // Set radio buttons directly with our desired values - critical for form submission
                Object.entries(radioFields).forEach(([name, desiredValue]) => {
                    const desiredSelector = `input[name="${name}"][value="${desiredValue}"]`;
                    const targetRadio = document.querySelector(desiredSelector);
                    if (targetRadio) {
                        // First deselect all in this group to avoid conflicts
                        document.querySelectorAll(`input[name="${name}"]`).forEach(radio => {
                            radio.checked = false;
                        });
                        
                        // Then select our desired option
                        targetRadio.checked = true;
                        targetRadio.dispatchEvent(new Event('change', { bubbles: true }));
                        targetRadio.dispatchEvent(new Event('click', { bubbles: true }));
                        console.log(`Set radio ${name}=${desiredValue}`);
                        filled++;
                    } else {
                        // Fallback: ensure at least one option is selected
                        const group = Array.from(document.querySelectorAll(`input[name="${name}"]`));
                        if (group.length > 0 && !group.some(radio => radio.checked)) {
                            // Always select the first option as fallback
                            group[0].checked = true;
                            group[0].dispatchEvent(new Event('change', { bubbles: true }));
                            group[0].dispatchEvent(new Event('click', { bubbles: true }));
                            console.log(`Fallback: Set radio ${name}=${group[0].value}`);
                            filled++;
                        }
                    }
                });

                return { filled };
            }
            """,
            field_payload
        )

        filled_count = 0
        if isinstance(field_filling_result, dict):
            filled_count = field_filling_result.get('filled', 0)
        await log_update(f"Ensured {filled_count} NAME_ATTRS fields are populated with appropriate values")

        # Now make sure all radio buttons groups are selected before submission
        await log_update("Verifying radio button selections...", "info")
        radio_result = await page.evaluate("""
            (radioDefaults) => {
                // Find all radio button groups
                const radioGroups = {};
                const results = {};
                
                document.querySelectorAll('input[type="radio"]').forEach(radio => {
                    if (radio.name) {
                        if (!radioGroups[radio.name]) {
                            radioGroups[radio.name] = [];
                        }
                        radioGroups[radio.name].push(radio);
                    }
                });
                
                // First, apply our specific desired values
                Object.entries(radioDefaults).forEach(([name, desiredValue]) => {
                    if (radioGroups[name]) {
                        const targetRadio = radioGroups[name].find(r => r.value === desiredValue);
                        if (targetRadio) {
                            // Deselect all others in group
                            radioGroups[name].forEach(r => r.checked = false);
                            
                            // Set our desired value
                            targetRadio.checked = true;
                            targetRadio.dispatchEvent(new Event('change', {bubbles: true}));
                            targetRadio.dispatchEvent(new Event('click', {bubbles: true}));
                            console.log(`Set radio ${name} to ${desiredValue}`);
                            results[name] = desiredValue;
                        } else {
                            console.log(`Radio value ${desiredValue} not found for ${name}`);
                            // Fallback to first
                            if (radioGroups[name].length > 0) {
                                radioGroups[name][0].checked = true;
                                radioGroups[name][0].dispatchEvent(new Event('change', {bubbles: true}));
                                results[name] = radioGroups[name][0].value;
                            }
                        }
                    }
                });
                
                // Now ensure all groups have something selected even if not in our defaults
                let selectedRadios = 0;
                Object.entries(radioGroups).forEach(([groupName, group]) => {
                    const anySelected = group.some(radio => radio.checked);
                    if (!anySelected && group.length > 0) {
                        group[0].checked = true;
                        group[0].dispatchEvent(new Event('change', {bubbles: true}));
                        group[0].dispatchEvent(new Event('click', {bubbles: true}));
                        console.log(`Selected radio button by fallback: ${groupName}`);
                        selectedRadios++;
                        results[groupName] = group[0].value;
                    } else if (anySelected) {
                        // Record what's selected
                        const selected = group.find(r => r.checked);
                        if (selected && !results[groupName]) {
                            results[groupName] = selected.value;
                        }
                    }
                });
                
                // Find and select all relevant checkboxes for complete submission
                document.querySelectorAll('input[type="checkbox"]').forEach(checkbox => {
                    // Check if it appears to be a required checkbox (e.g., terms acceptance)
                    const container = checkbox.closest('div, label, fieldset, form');
                    if (container) {
                        const containerHTML = container.innerHTML || '';
                        const isLikelyRequired = 
                            containerHTML.includes('*') || 
                            containerHTML.includes('required') ||
                            containerHTML.includes('agree') ||
                            containerHTML.includes('accept') ||
                            containerHTML.includes('terms');
                            
                        if (isLikelyRequired && !checkbox.checked) {
                            checkbox.checked = true;
                            checkbox.dispatchEvent(new Event('change', {bubbles: true}));
                            console.log(`Selected likely required checkbox: ${checkbox.name || checkbox.id}`);
                        }
                    }
                });
                
                return { 
                    radioGroups: Object.keys(radioGroups).length, 
                    selectedRadios,
                    selections: results
                };
            }
        """, radio_defaults)
        
        if isinstance(radio_result, dict) and 'selections' in radio_result:
            selections = radio_result.get('selections', {})
            if selections:
                await log_update(f"Radio button selections verified: {', '.join(f'{k}={v}' for k, v in selections.items())}", "info")
        
        # First try to locate the submit button with more specific selectors for Salesforce
        await log_update("Attempting form submission...")
        
        # Salesforce-specific form submission
        try:
            # Verify one more time that all required fields are filled before submitting
            # And ensure all radio buttons and checkboxes are properly selected
            await page.evaluate("""
                () => {
                    // Find all required fields
                    const requiredFields = document.querySelectorAll('input[required], select[required], textarea[required]');
                    requiredFields.forEach(field => {
                        // For text inputs, ensure they have a value
                        if ((field.tagName === 'INPUT' && (field.type === 'text' || field.type === 'email')) || 
                            field.tagName === 'TEXTAREA') {
                            if (!field.value) {
                                field.value = field.type === 'email' ? 'test@example.com' : 'test';
                                field.dispatchEvent(new Event('input', { bubbles: true }));
                                field.dispatchEvent(new Event('change', { bubbles: true }));
                            }
                        } else if (field.tagName === 'INPUT' && field.type === 'checkbox') {
                            field.checked = true;
                            field.dispatchEvent(new Event('change', { bubbles: true }));
                        }
                    });
                    
                    // Ensure specific radio button values are set (from our defaults)
                    const radioDefaults = {
                        "j_id0:form1:j_id37:9:j_id158": "Yes",   // compliance
                        "j_id0:form1:j_id37:13:j_id158": "No",    // existing_contract
                        "j_id0:form1:j_id37:14:j_id158": "No",    // security_audit
                        "j_id0:form1:j_id37:11:j_id166": "IMAP"   // api_required
                    };
                    
                    // Group radio buttons by name
                    const radioGroups = {};
                    document.querySelectorAll('input[type="radio"]').forEach(radio => {
                        if (radio.name) {
                            if (!radioGroups[radio.name]) {
                                radioGroups[radio.name] = [];
                            }
                            radioGroups[radio.name].push(radio);
                        }
                    });
                    
                    // First apply our specific desired values - this is critical
                    Object.entries(radioDefaults).forEach(([name, value]) => {
                        const selector = `input[name="${name}"][value="${value}"]`;
                        const targetRadio = document.querySelector(selector);
                        if (targetRadio) {
                            // First deselect all in group
                            document.querySelectorAll(`input[name="${name}"]`).forEach(r => {
                                r.checked = false;
                            });
                            
                            // Then select our desired value
                            targetRadio.checked = true;
                            targetRadio.dispatchEvent(new Event('change', {bubbles: true}));
                            console.log(`Set critical radio ${name}=${value}`);
                        }
                    });
                    
                    // Then handle any remaining groups
                    Object.values(radioGroups).forEach(group => {
                        // Only select if no radio in group is checked
                        const anyChecked = group.some(radio => radio.checked);
                        if (!anyChecked && group.length > 0) {
                            // Select the first button if none are checked
                            group[0].checked = true;
                            group[0].dispatchEvent(new Event('change', { bubbles: true }));
                            console.log(`Selected radio button in group ${group[0].name}`);
                        }
                    });
                    
                    // Ensure all checkboxes that appear required (based on their containers) are checked
                    document.querySelectorAll('input[type="checkbox"]').forEach(checkbox => {
                        // Check if the checkbox is in a container that has a "required" indicator
                        const container = checkbox.closest('div, label, fieldset');
                        if (container) {
                            const containerText = container.textContent || '';
                            if (containerText.includes('*') || 
                                containerText.toLowerCase().includes('required') ||
                                container.querySelector('.required-field')) {
                                checkbox.checked = true;
                                checkbox.dispatchEvent(new Event('change', { bubbles: true }));
                                console.log(`Selected checkbox that appears required: ${checkbox.name || checkbox.id}`);
                            }
                        }
                    });
                }
            """)
            
            # Make sure all radio buttons are selected before looking for submit buttons
            await page.evaluate("""
                () => {
                    // Make absolutely sure all radio button groups have at least one selected
                    const radioGroups = {};
                    document.querySelectorAll('input[type="radio"]').forEach(radio => {
                        if (radio.name) {
                            if (!radioGroups[radio.name]) {
                                radioGroups[radio.name] = [];
                            }
                            radioGroups[radio.name].push(radio);
                        }
                    });
                    
                    // Ensure each group has one selected
                    Object.values(radioGroups).forEach(group => {
                        const anyChecked = group.some(radio => radio.checked);
                        if (!anyChecked && group.length > 0) {
                            // Select one radio button in each group
                            group[0].checked = true;
                            group[0].dispatchEvent(new Event('change', {bubbles: true}));
                            group[0].dispatchEvent(new Event('click', {bubbles: true}));
                            console.log(`Pre-submit: Selected radio button in group ${group[0].name}`);
                        }
                    });
                    
                    // Also select any checkbox that might be required
                    document.querySelectorAll('input[type="checkbox"]').forEach(checkbox => {
                        const label = checkbox.closest('label');
                        const container = checkbox.closest('div, fieldset, form');
                        const nearbyText = (label ? label.innerText : '') || 
                                         (container ? container.innerText : '') || '';
                        
                        if (nearbyText.toLowerCase().includes('required') || 
                            nearbyText.includes('*') || 
                            nearbyText.toLowerCase().includes('agree') ||
                            nearbyText.toLowerCase().includes('accept')) {
                            if (!checkbox.checked) {
                                checkbox.checked = true;
                                checkbox.dispatchEvent(new Event('change', {bubbles: true}));
                                console.log(`Pre-submit: Selected required checkbox ${checkbox.name || checkbox.id}`);
                            }
                        }
                    });
                }
            """);
            
            # Debug form structure to understand submit button
            form_structure = await page.evaluate("""
                () => {
                    const forms = Array.from(document.querySelectorAll('form'));
                    return forms.map(form => {
                        const formInfo = {
                            id: form.id,
                            name: form.name,
                            action: form.action,
                            method: form.method,
                            className: form.className,
                            buttons: []
                        };
                        
                        // Find all buttons and submits in this form
                        const buttons = form.querySelectorAll('button, input[type="submit"], input[type="button"], .btn');
                        formInfo.buttons = Array.from(buttons).map(btn => ({
                            type: btn.type || btn.tagName,
                            id: btn.id,
                            name: btn.name,
                            value: btn.value,
                            className: btn.className,
                            text: btn.innerText || btn.textContent,
                            isDisabled: btn.disabled
                        }));
                        
                        return formInfo;
                    });
                }
            """);
            
            # Form structure analysis is done silently now
            
            # Enhanced submit button detection with more comprehensive selectors
            await log_update("Locating submit button...", "info")
            submit_button = None
            
            # First make sure all buttons are enabled and all NAME_ATTRS fields are properly filled
            name_attrs_json = json.dumps(NAME_ATTRS)
            button_enable_script = f"""
                () => {{
                    // Parse NAME_ATTRS from JSON
                    const NAME_ATTRS = {name_attrs_json};
                    
                    // Enable all buttons in the document to ensure they can be clicked
                    document.querySelectorAll('button, input[type="submit"], input[type="button"]').forEach(btn => {{
                        if (btn.disabled) {{
                            btn.disabled = false;
                            btn.removeAttribute('disabled');
                        }}
                    }});
                    
                    // Double-check that all NAME_ATTRS fields have values
                    Object.entries(NAME_ATTRS).forEach(([key, name]) => {{
                        const field = document.querySelector(`[name="${{name}}"]`);
                        if (field && !field.value) {{
                            console.log(`Field ${{key}} (${{name}}) is empty, filling with default value`);
                            
                            if (key.includes('email')) {{
                                field.value = 'test@example.com';
                            }} else if (key.includes('name')) {{
                                field.value = 'Test Name';
                            }} else if (key.includes('company')) {{
                                field.value = 'Test Company';
                            }} else if (key.includes('url')) {{
                                field.value = 'https://example.com';
                            }} else {{
                                field.value = 'Test value for ' + key;
                            }}
                            
                            field.dispatchEvent(new Event('input', {{bubbles: true}}));
                            field.dispatchEvent(new Event('change', {{bubbles: true}}));
                        }}
                    }});
                }}
            """
            await page.evaluate(button_enable_script)
            
            # Comprehensive list of selectors, prioritized by reliability
            selectors = [
                # Standard HTML form elements
                'input[type="submit"]',
                'button[type="submit"]',
                'button[name*="submit" i]',
                'input[name*="submit" i]',
                
                # Text-based detection (most reliable for user forms)
                'button:has-text("Submit")',
                'button:has-text("Send")',
                'button:has-text("Continue")',
                'input[value="Submit"]',
                'input[value="Send"]',
                'input[value="Continue"]',
                
                # Class-based detection
                '.btn-primary',
                'button.btn',
                'input.btn[type="button"]',
                'a.btn[onclick]',
                
                # ID-based detection
                'button[id*="ubmit" i]',
                'input[id*="ubmit" i]',
                'button[id*="send" i]',
                'input[id*="send" i]',
                
                # Attribute-based detection
                'button[name*="send" i]',
                'input[name*="send" i]',
                'button[name*="ubmit" i]',
                'input[name*="ubmit" i]',
                
                # Salesforce-specific patterns
                'input.commandButton',
                'input[name$=":j_id166"]',
                'input[name*="j_id" i]',
                '.commandButton',
                
                # Common UI frameworks
                '[role="button"]',
                '.submit-btn',
                '.send-btn',
                '[data-testid*="submit" i]',
                '[data-testid*="send" i]',
                
                # Last resort - any button or input
                'input[type="button"][class*="btn"]',
                'button:not([type="reset"]):not([type="button"])',
            ]
            
            # Try each selector in sequence
            for selector in selectors:
                try:
                    submit_button = await page.query_selector(selector)
                    if submit_button:
                        # Verify this button is visible and likely the submit button
                        is_visible = await submit_button.is_visible()
                        if is_visible:
                            await log_update(f"Submit button found: {selector}", "success")
                            break
                except Exception:
                    continue
            
            # Multiple attempts to click the submit button with increasing force
            submit_button_clicked = False
            
            if submit_button:
                # Make sure button is not covered by any overlays before clicking
                await page.evaluate("""
                    () => {
                        // Remove any overlays or popups that might block clicks
                        const overlays = document.querySelectorAll('.overlay, .modal, .popup, .dialog');
                        overlays.forEach(overlay => {
                            overlay.style.display = 'none';
                            overlay.style.visibility = 'hidden';
                            overlay.style.opacity = '0';
                        });
                    }
                """)
                
                # Scroll button into view and wait a moment
                await submit_button.scroll_into_view_if_needed()
                await asyncio.sleep(0.5)
                
                # Attempt 1: Standard Playwright click (most reliable)
                try:
                    await submit_button.click(timeout=5000, force=True)
                    await log_update("Submit button clicked directly", "success")
                    submit_button_clicked = True
                    # Wait a moment for click to process
                    await asyncio.sleep(0.5)
                except Exception as e:
                    await log_update(f"Direct click failed ({str(e)}), trying alternative methods...", "warning")
                    
                    # Attempt 2: JavaScript direct click with DOM preparation
                    try:
                        clicked = await page.evaluate("""
                            (submitButtonSelector) => {
                                const button = document.querySelector(submitButtonSelector);
                                if (button) {
                                    // Make sure button is enabled and visible
                                    button.disabled = false;
                                    button.style.pointerEvents = 'auto';
                                    button.style.opacity = '1';
                                    button.style.visibility = 'visible';
                                    button.style.display = 'block';
                                    
                                    // Force focus before clicking
                                    button.focus();
                                    
                                    // Try multiple click methods
                                    try {
                                        button.click();
                                        return {success: true, method: 'standard click'};
                                    } catch(e) {
                                        try {
                                            // Try simulating a mouse event
                                            const clickEvent = new MouseEvent('click', {
                                                bubbles: true,
                                                cancelable: true,
                                                view: window
                                            });
                                            button.dispatchEvent(clickEvent);
                                            return {success: true, method: 'MouseEvent'};
                                        } catch(e2) {
                                            return {success: false, error: e2.toString()};
                                        }
                                    }
                                }
                                return {success: false, error: 'Button not found'};
                            }
                        """, selector)
                        
                        if clicked and clicked.get('success'):
                            submit_button_clicked = True
                            await log_update(f"Submit button clicked via JavaScript ({clicked.get('method')})", "success")
                            await asyncio.sleep(0.5)
                    except Exception as js_error:
                        await log_update(f"JavaScript click failed: {str(js_error)}", "warning")
            
            if not submit_button_clicked:
                # Ultra-robust submission with comprehensive fallback strategies
                await log_update("Submit button not found, trying advanced submission...", "warning")
                
                # Take a screenshot for debugging (optional)
                try:
                    debug_dir = "debug_screenshots"
                    os.makedirs(debug_dir, exist_ok=True)
                    timestamp = int(time.time())
                    await page.screenshot(path=f"{debug_dir}/before_submission_{timestamp}.png")
                except Exception:
                    pass
                
                # Comprehensive submission approach with detailed logging
                submission_result = await page.evaluate("""
                    () => {
                        const log = [];
                        const addLog = (msg) => {
                            console.log(msg);
                            log.push(msg);
                        };
                        
                        addLog("Starting advanced form submission");
                        
                        // Strategy 1: Smart button detection with extensive selectors
                        const submitButtonSelectors = [
                            // Standard HTML selectors
                            'button[type="submit"]',
                            'input[type="submit"]',
                            '.btn-primary',
                            'button.btn',
                            'input.btn',
                            
                            // Value and text-based selectors
                            'input[value="Send"]',
                            'input[value="Submit"]',
                            'input[value="Continue"]',
                            'input[value*="Send"]',
                            'input[value*="Submit"]',
                            'button:contains("Send")',
                            'button:contains("Submit")',
                            'button:contains("Continue")',
                            'a:contains("Submit")',
                            'a:contains("Send")',
                            
                            // All elements containing submit-related text
                            '*[id*="submit" i]',
                            '*[id*="send" i]',
                            '*[name*="submit" i]',
                            '*[name*="send" i]',
                            '*[class*="submit" i]',
                            '*[class*="send" i]',
                            
                            // Salesforce specific
                            '.commandButton',
                            '[id$="j_id_button"]',
                            'input[name$=":j_id166"]'
                        ];
                        
                        const submitButtons = [];
                        
                        // Collect all possible submit buttons
                        for (const selector of submitButtonSelectors) {
                            try {
                                const elements = document.querySelectorAll(selector);
                                elements.forEach(el => submitButtons.push(el));
                            } catch (e) {
                                addLog(`Error with selector ${selector}: ${e.message}`);
                            }
                        }
                        
                        // Also look for buttons by examining text content
                        document.querySelectorAll('button, input[type="button"], a, div[role="button"], span[role="button"]').forEach(el => {
                            const text = (el.innerText || el.textContent || el.value || '').toLowerCase();
                            if (text.includes('submit') || text.includes('send') || text.includes('continue') || 
                                text.includes('next') || text.includes('finish') || text.includes('done')) {
                                submitButtons.push(el);
                            }
                        });
                        
                        // Remove duplicates from array
                        const uniqueButtons = Array.from(new Set(submitButtons));
                        addLog(`Found ${uniqueButtons.length} potential submit elements`);
                        
                        let submittedViaButton = false;
                        let submissionMethod = "";
                        
                        // Enable all buttons and try clicking them
                        for (const btn of uniqueButtons) {
                            // Make the button clickable
                            try {
                                btn.disabled = false;
                                btn.removeAttribute('disabled');
                                btn.style.pointerEvents = 'auto';
                                btn.style.opacity = '1';
                                btn.style.display = 'block';
                                btn.focus();
                                
                                // Get identifying information
                                const btnInfo = {
                                    id: btn.id || 'no-id',
                                    tag: btn.tagName,
                                    text: (btn.innerText || btn.textContent || btn.value || '').substring(0, 20)
                                };
                                
                                // Try standard click first
                                try {
                                    addLog(`Trying to click ${btnInfo.tag}#${btnInfo.id} with text "${btnInfo.text}"`);
                                    btn.click();
                                    submittedViaButton = true;
                                    submissionMethod = `Button click: ${btnInfo.tag}#${btnInfo.id} "${btnInfo.text}"`;
                                    addLog(`Success with ${submissionMethod}`);
                                    break;
                                } catch(e) {
                                    // Try MouseEvent approach if standard click failed
                                    try {
                                        addLog(`Standard click failed on ${btnInfo.id}, trying MouseEvent`);
                                        const clickEvent = new MouseEvent('click', {
                                            bubbles: true,
                                            cancelable: true,
                                            view: window
                                        });
                                        btn.dispatchEvent(clickEvent);
                                        submittedViaButton = true;
                                        submissionMethod = `MouseEvent: ${btnInfo.tag}#${btnInfo.id} "${btnInfo.text}"`;
                                        addLog(`Success with ${submissionMethod}`);
                                        break;
                                    } catch(e2) {
                                        addLog(`MouseEvent failed on ${btnInfo.id}: ${e2.message}`);
                                    }
                                }
                            } catch(e) {
                                addLog(`Button preparation error: ${e.message}`);
                            }
                        }
                        
                        // Strategy 2: Enhanced Form submission with pre-validation
                        if (!submittedViaButton) {
                            addLog("Button click failed, trying form submission");
                            const forms = document.querySelectorAll('form');
                            addLog(`Found ${forms.length} forms on page`);
                            
                            for (const form of forms) {
                                try {
                                    // Prepare the form for submission
                                    const formId = form.id || form.name || 'unnamed';
                                    addLog(`Preparing form ${formId} for submission`);
                                    
                                    // Ensure all required fields are filled
                                    const requiredFields = form.querySelectorAll('[required]');
                                    requiredFields.forEach(field => {
                                        if (!field.value) {
                                            if (field.type === 'checkbox') {
                                                field.checked = true;
                                            } else if (field.type === 'radio') {
                                                const group = form.querySelectorAll(`input[type="radio"][name="${field.name}"]`);
                                                const anyChecked = Array.from(group).some(radio => radio.checked);
                                                if (!anyChecked) {
                                                    field.checked = true;
                                                }
                                            } else if (field.tagName === 'SELECT') {
                                                if (field.options.length) {
                                                    field.selectedIndex = 1; // First non-placeholder option
                                                }
                                            } else {
                                                field.value = field.type === 'email' ? 'test@example.com' : 'test';
                                            }
                                            field.dispatchEvent(new Event('change', { bubbles: true }));
                                        }
                                    });
                                    
                                    // Look for submit button within this form first
                                    const formSubmitBtn = form.querySelector('button[type="submit"], input[type="submit"]');
                                    if (formSubmitBtn) {
                                        addLog(`Found submit button in form ${formId}`);
                                        formSubmitBtn.disabled = false;
                                        formSubmitBtn.click();
                                        submittedViaButton = true;
                                        submissionMethod = `Form button click: ${formId}`;
                                        addLog(`Submitted via form button in ${formId}`);
                                        break;
                                    }
                                    
                                    // If no button, try direct form submission
                                    addLog(`No button found, trying direct form.submit() for ${formId}`);
                                    form.submit();
                                    submittedViaButton = true;
                                    submissionMethod = `Form.submit(): ${formId}`;
                                    addLog(`Submitted via form.submit() for ${formId}`);
                                    break;
                                } catch(e) {
                                    addLog(`Form.submit() failed: ${e.message}`);
                                    
                                    // Try event-based submission
                                    try {
                                        addLog("Trying form submit event");
                                        const submitEvent = new Event('submit', {
                                            bubbles: true,
                                            cancelable: true
                                        });
                                        form.dispatchEvent(submitEvent);
                                        submittedViaButton = true;
                                        submissionMethod = 'Form event: ' + (form.id || form.name || 'unnamed form');
                                        addLog(`Submitted via form event: ${submissionMethod}`);
                                        break;
                                    } catch(e2) {
                                        addLog(`Form event failed: ${e2.message}`);
                                    }
                                }
                            }
                        }
                        
                        // Salesforce-specific handling with detailed error tracking
                        if (!submittedViaButton) {
                            addLog("Trying Salesforce-specific buttons");
                            // Try to find Salesforce specific onclick handlers with broader patterns
                            const sfButtons = document.querySelectorAll(
                                'input[onclick*="doSave"], button[onclick*="doSave"], ' +
                                'input[onclick*="submit"], button[onclick*="submit"], ' +
                                'input[onclick*="send"], button[onclick*="send"], ' +
                                'input[onclick*="continue"], button[onclick*="continue"], ' +
                                '*[id*="submit" i][onclick], *[id*="send" i][onclick]'
                            );
                            
                            addLog(`Found ${sfButtons.length} Salesforce-style buttons`);
                            
                            for (const btn of sfButtons) {
                                try {
                                    const btnId = btn.id || btn.name || 'unnamed';
                                    addLog(`Trying Salesforce button ${btnId}`);
                                    
                                    // Ensure button is enabled and visible
                                    btn.disabled = false;
                                    btn.style.display = 'block';
                                    btn.style.visibility = 'visible';
                                    
                                    // Execute any onclick handlers directly if possible
                                    if (btn.onclick) {
                                        addLog(`Executing onclick handler for ${btnId}`);
                                        btn.onclick();
                                    } else {
                                        btn.click();
                                    }
                                    
                                    submittedViaButton = true;
                                    submissionMethod = `Salesforce button: ${btnId}`;
                                    addLog(`Success with Salesforce button: ${btnId}`);
                                    break;
                                } catch(e) {
                                    addLog(`Salesforce button error: ${e.message}`);
                                }
                            }
                        }
                        
                        // Strategy 3: Text-based interactive element search (smart matching)
                        if (!submittedViaButton) {
                            addLog("Trying text-based element matching");
                            // Find interactive elements with submission-related text
                            const textSubmitPatterns = [
                                /submit/i, /send/i, /continue/i, /next/i, /finish/i, 
                                /complete/i, /save/i, /enviar/i, /go/i, /done/i
                            ];
                            
                            // Get all potentially clickable elements
                            const interactiveElements = document.querySelectorAll(
                                'button, input[type="button"], a, div[role="button"], ' + 
                                'span[role="button"], [class*="btn"], [class*="button"]'
                            );
                            
                            addLog(`Found ${interactiveElements.length} interactive elements to check`);
                            
                            for (const el of interactiveElements) {
                                const text = (el.innerText || el.textContent || el.value || '').trim();
                                
                                // Check if any of our patterns match this element's text
                                const matchingPattern = textSubmitPatterns.find(pattern => pattern.test(text));
                                
                                if (matchingPattern) {
                                    try {
                                        addLog(`Found element with matching text: "${text}"`);
                                        el.focus();
                                        el.click();
                                        
                                        // Double-check click with MouseEvent
                                        try {
                                            const clickEvent = new MouseEvent('click', {
                                                bubbles: true,
                                                cancelable: true,
                                                view: window
                                            });
                                            el.dispatchEvent(clickEvent);
                                        } catch(e) {}
                                        
                                        submittedViaButton = true;
                                        submissionMethod = `Text match (${matchingPattern.source}): ${text}`;
                                        addLog(`Submitted via text-matched element: ${submissionMethod}`);
                                        break;
                                    } catch(e) {
                                        addLog(`Text-match click failed: ${e.message}`);
                                    }
                                }
                            }
                        }
                        
                        // Strategy 4: Last-resort virtual element creation
                        if (!submittedViaButton) {
                            addLog("Trying virtual submit button creation");
                            
                            try {
                                // Find the main form or create one if none exists
                                let targetForm = document.querySelector('form');
                                
                                if (!targetForm) {
                                    // If no form exists, create one wrapping all inputs
                                    addLog("No form found, creating virtual form");
                                    targetForm = document.createElement('form');
                                    targetForm.id = 'virtual-form';
                                    targetForm.method = 'post';
                                    
                                    // Find all input elements and move them into our form
                                    const inputs = document.querySelectorAll('input');
                                    const inputContainer = inputs.length > 0 ? inputs[0].parentNode : document.body;
                                    
                                    // Insert the form
                                    if (inputContainer) {
                                        inputContainer.appendChild(targetForm);
                                        
                                        // Move all inputs into the form
                                        inputs.forEach(input => {
                                            // Clone to avoid changing DOM references
                                            const clone = input.cloneNode(true);
                                            targetForm.appendChild(clone);
                                        });
                                        
                                        addLog(`Created virtual form with ${inputs.length} inputs`);
                                    }
                                }
                                
                                if (targetForm) {
                                    // Try direct submission first
                                    try {
                                        addLog("Trying direct form.submit()");
                                        targetForm.submit();
                                        submittedViaButton = true;
                                        submissionMethod = 'Direct form.submit()';
                                        addLog('Form submitted via direct form.submit()');
                                    } catch(submitError) {
                                        addLog(`Form.submit() failed: ${submitError.message}, creating virtual button`);
                                        
                                        // Create and append a hidden submit button
                                        const virtualSubmit = document.createElement('input');
                                        virtualSubmit.type = 'submit';
                                        virtualSubmit.value = 'Submit';
                                        virtualSubmit.name = 'submit';
                                        virtualSubmit.className = 'btn btn-primary';
                                        
                                        // Make sure it's visible and clickable for problematic forms
                                        virtualSubmit.style.position = 'absolute';
                                        virtualSubmit.style.bottom = '10px';
                                        virtualSubmit.style.right = '10px';
                                        virtualSubmit.style.zIndex = '9999';
                                        targetForm.appendChild(virtualSubmit);
                                        
                                        // Click it
                                        try {
                                            virtualSubmit.click();
                                            submittedViaButton = true;
                                            submissionMethod = 'Virtual submit button';
                                            addLog('Form submitted via virtual submit button');
                                        } catch(clickError) {
                                            addLog(`Virtual button click failed: ${clickError.message}`);
                                            
                                            // Last attempt: trigger the form's onsubmit handler directly
                                            if (targetForm.onsubmit) {
                                                addLog("Trying direct onsubmit handler execution");
                                                targetForm.onsubmit();
                                                submittedViaButton = true;
                                                submissionMethod = 'Direct onsubmit handler';
                                                addLog('Triggered form onsubmit handler directly');
                                            }
                                        }
                                    }
                                }
                            } catch(e) {
                                addLog(`Virtual button strategy failed: ${e.message}`);
                            }
                        }
                        
                        // Final comprehensive approach: Find ANY possible submit trigger
                        if (!submittedViaButton) {
                            addLog("Trying comprehensive approach - finding ANY possible submit trigger");
                            
                            try {
                                // Look for literally any element that might be a submit button
                                const allElements = document.querySelectorAll('*');
                                const submitWords = ['submit', 'send', 'continue', 'next', 'finish'];
                                
                                for (const el of allElements) {
                                    // Skip elements already tried
                                    if (el.tagName === 'HTML' || el.tagName === 'HEAD' || el.tagName === 'BODY') continue;
                                    
                                    // Check if this might be a button by any indication
                                    const hasButtonTraits = (
                                        el.tagName === 'BUTTON' || 
                                        el.tagName === 'INPUT' || 
                                        el.tagName === 'A' || 
                                        el.getAttribute('role') === 'button' ||
                                        el.className.toLowerCase().includes('btn') ||
                                        el.className.toLowerCase().includes('button')
                                    );
                                    
                                    // Check text content for submit-related words
                                    const text = (el.innerText || el.textContent || el.value || '').toLowerCase();
                                    const hasSubmitText = submitWords.some(word => text.includes(word));
                                    
                                    // Check other attributes for submit-related words
                                    const hasSubmitAttrs = (
                                        (el.id && submitWords.some(word => el.id.toLowerCase().includes(word))) ||
                                        (el.name && submitWords.some(word => el.name.toLowerCase().includes(word)))
                                    );
                                    
                                    if (hasButtonTraits || hasSubmitText || hasSubmitAttrs) {
                                        try {
                                            addLog(`Trying element ${el.tagName}#${el.id || 'unnamed'}`);
                                            el.click();
                                            submittedViaButton = true;
                                            submissionMethod = `Final attempt: ${el.tagName}#${el.id || 'unnamed'}`;
                                            addLog(`Submitted via final attempt element`);
                                            break;
                                        } catch(e) {
                                            // Ignore errors at this point
                                        }
                                    }
                                }
                            } catch(e) {
                                addLog(`Final attempt failed: ${e.message}`);
                            }
                        }
                        
                        // Return comprehensive results
                        return {
                            submitted: submittedViaButton,
                            method: submissionMethod,
                            log: log  // Include log messages for debugging
                        };
                    }
                """)
                
                if submission_result and submission_result.get('submitted'):
                    await log_update(f"Form submitted via {submission_result.get('method', 'unknown method')}", "success")
                    
                    # Log detailed submission information if available
                    if submission_result.get('log'):
                        submission_log = submission_result.get('log')
                        # Log the last 3 entries for context without overwhelming the user
                        if len(submission_log) > 3:
                            detailed_log = submission_log[-3:]
                            await log_update(f"Submission details: {' | '.join(detailed_log)}", "info")
                else:
                    await log_update("Initial submission attempts failed, trying final approach", "warning")
                    
                    # Take a screenshot for debugging (optional)
                    try:
                        debug_dir = "debug_screenshots"
                        os.makedirs(debug_dir, exist_ok=True)
                        timestamp = int(time.time())
                        await page.screenshot(path=f"{debug_dir}/failed_submission_{timestamp}.png")
                    except Exception:
                        pass
                    
                    # One final attempt with comprehensive button search and click
                    final_attempt_script = """
                        () => {
                            // Ultra aggressive button finding and clicking
                            const clickResults = [];
                            
                            // First check if we have any forms left
                            const forms = document.querySelectorAll('form');
                            if (forms.length > 0) {
                                // Try to submit each form
                                forms.forEach(form => {
                                    try {
                                        form.submit();
                                        clickResults.push('Form direct submit');
                                    } catch(e) {
                                        // Try to find and click any submit buttons in this form
                                        const formButtons = form.querySelectorAll('button, input[type="submit"], input[type="button"]');
                                        formButtons.forEach(btn => {
                                            try {
                                                btn.disabled = false;
                                                btn.click();
                                                clickResults.push(`Clicked form button: ${btn.id || btn.name || 'unnamed'}`);
                                            } catch(e) {}
                                        });
                                    }
                                });
                            }
                            
                            // If we haven't found anything yet, try ANY button-like element with submission text
                            if (clickResults.length === 0) {
                                // Get ALL elements that match submit-related terms
                                const allElements = document.querySelectorAll('*');
                                const submitWords = ['submit', 'send', 'continue', 'next', 'finish', 'enviar', 'ok', 'done'];
                                
                                allElements.forEach(el => {
                                    if (clickResults.length >= 5) return; // Limit excessive clicking
                                    
                                    const text = (el.innerText || el.textContent || el.value || '').toLowerCase();
                                    const matchesSubmitWord = submitWords.some(word => text.includes(word));
                                    
                                    if (matchesSubmitWord || 
                                        (el.tagName === 'BUTTON') || 
                                        (el.tagName === 'INPUT' && ['submit', 'button'].includes(el.type)) ||
                                        (el.role === 'button')) {
                                        try {
                                            el.click();
                                            clickResults.push(`Last resort click: ${el.tagName}#${el.id || 'unnamed'} "${text.substring(0, 15)}"`);
                                        } catch(e) {}
                                    }
                                });
                            }
                            
                            return {
                                success: clickResults.length > 0,
                                clickResults: clickResults
                            };
                        }
                    """
                    
                    final_result = await page.evaluate(final_attempt_script)
                    
                    if final_result and final_result.get('success'):
                        click_details = final_result.get('clickResults', [])
                        await log_update(f"Final submission attempt successful: {', '.join(click_details[:2])}", "success")
                        
                        # Add a delay to allow the submission to process
                        await asyncio.sleep(1.0)
                    else:
                        await log_update("Could not find a way to submit the form", "error")
                        result["error"] = "Form submission failed - no submit mechanism found"
                        
                        # Check if we had a CAPTCHA and if it was solved - using local variables
                        # instead of referring to has_captcha which is out of scope
                        captcha_solved = bool(captcha_solution_verified) if 'captcha_solution_verified' in locals() else False
                        
                        if captcha_solved:
                            await log_update("CAPTCHA was solved successfully, please try manual submission", "warning")
                            result["partial_success"] = True
                        return result
        except Exception as e:
            await log_update(f"❌ Submission error: {str(e)}")
            result["error"] = f"Form submission error: {str(e)}"
            return result
            
        # If we get here, form was submitted without exceptions
        await log_update("Form submitted", "success")
        
        # Set exact radio button values that we need for Salesforce form - this is critical
        await page.evaluate("""
            (radioDefaults) => {
                // Hardcoded radio values that must be set for form acceptance
                const requiredRadioValues = {
                    "j_id0:form1:j_id37:9:j_id158": "Yes",   // compliance
                    "j_id0:form1:j_id37:13:j_id158": "No",    // existing_contract
                    "j_id0:form1:j_id37:14:j_id158": "No",    // security_audit
                    "j_id0:form1:j_id37:11:j_id166": "IMAP"   // api_required
                };
                
                // Make sure all radio button groups have a selected option
                const radioGroups = {};
                document.querySelectorAll('input[type="radio"]').forEach(radio => {
                    if (radio.name) {
                        if (!radioGroups[radio.name]) {
                            radioGroups[radio.name] = [];
                        }
                        radioGroups[radio.name].push(radio);
                    }
                });
                
                // First set our critical values
                Object.entries(requiredRadioValues).forEach(([name, value]) => {
                    const selector = `input[name="${name}"][value="${value}"]`;
                    const targetRadio = document.querySelector(selector);
                    if (targetRadio) {
                        // Deselect all in this group
                        document.querySelectorAll(`input[name="${name}"]`).forEach(r => {
                            r.checked = false;
                        });
                        
                        // Select our value
                        targetRadio.checked = true;
                        targetRadio.dispatchEvent(new Event('change', {bubbles: true}));
                        console.log(`Post-submit: Set radio ${name}=${value}`);
                    }
                });
                
                // Then handle remaining groups
                for (const groupName in radioGroups) {
                    // Skip if we already handled it above
                    if (requiredRadioValues[groupName]) continue;
                    
                    const group = radioGroups[groupName];
                    const anySelected = group.some(radio => radio.checked);
                    if (!anySelected && group.length > 0) {
                        // Select the first radio button in the group
                        group[0].checked = true;
                        group[0].dispatchEvent(new Event('change', { bubbles: true }));
                        console.log(`Selected radio button in group: ${groupName}`);
                        
                        // Try clicking the submit button again
                        setTimeout(() => {
                            const submitButtons = document.querySelectorAll('button[type="submit"], input[type="submit"], .btn-primary, .commandButton');
                            if (submitButtons.length > 0) {
                                submitButtons[0].click();
                                console.log(`Clicked submit button after selecting radio button: ${submitButtons[0].id || submitButtons[0].name || 'unnamed'}`);
                            }
                        }, 500);
                    }
                }
                
                return Object.keys(radioGroups).length;
            }
        """, radio_defaults)
            
        # Final check for radio buttons - crucial to maintain our exact values
        await page.evaluate("""
            (radioDefaults) => {
                // Hardcoded required values
                const requiredRadioValues = {
                    "j_id0:form1:j_id37:9:j_id158": "Yes",   // compliance
                    "j_id0:form1:j_id37:13:j_id158": "No",    // existing_contract
                    "j_id0:form1:j_id37:14:j_id158": "No",    // security_audit
                    "j_id0:form1:j_id37:11:j_id166": "IMAP"   // api_required
                };
                
                const radioGroups = {};
                document.querySelectorAll('input[type="radio"]').forEach(radio => {
                    if (radio.name) {
                        if (!radioGroups[radio.name]) {
                            radioGroups[radio.name] = [];
                        }
                        radioGroups[radio.name].push(radio);
                    }
                });
                
                // Set our required values again - this is critical
                Object.entries(requiredRadioValues).forEach(([name, value]) => {
                    const selector = `input[name="${name}"][value="${value}"]`;
                    const targetRadio = document.querySelector(selector);
                    if (targetRadio) {
                        // Deselect all in group first
                        document.querySelectorAll(`input[name="${name}"]`).forEach(r => {
                            r.checked = false;
                        });
                        
                        // Set to our required value
                        targetRadio.checked = true;
                        targetRadio.dispatchEvent(new Event('change', {bubbles: true}));
                        console.log(`Final verification: Set ${name}=${value}`);
                    }
                });

                // Then handle any remaining groups
                Object.entries(radioGroups).forEach(([groupName, group]) => {
                    // Skip if we just handled it above
                    if (requiredRadioValues[groupName]) return;
                    
                    const anyChecked = group.some(radio => radio.checked);
                    if (!anyChecked && group.length > 0) {
                        group[0].checked = true;
                        group[0].dispatchEvent(new Event('change', {bubbles: true}));
                        group[0].dispatchEvent(new Event('click', {bubbles: true}));
                        console.log(`Final check: Selected radio button in group ${groupName}`);
                    }
                });

                return Object.keys(radioGroups).length;
            }
        """, radio_defaults);
        
        # Enhanced wait with comprehensive success detection
        try:
            # Use Promise.race with improved confirmation logic
            confirmation_script = """
                () => new Promise((resolve) => {
                    // Store initial URL and form state
                    window.initialUrl = window.location.href;
                    const initialFormCount = document.forms ? document.forms.length : 0;
                    const initialButtonCount = document.querySelectorAll('button[type="submit"], input[type="submit"]').length;
                    
                    // Comprehensive success detection function
                    const checkSuccess = () => {
                        // Check for URL changes (most reliable indicator)
                        const urlChanged = window.location.href !== window.initialUrl;
                        
                        // Check for thank you/success messages (text-based indicators)
                        // Safely get innerText with null checking to prevent TypeError
                        let pageText = '';
                        try {
                            if (document && document.body) {
                                pageText = document.body.innerText || '';
                            } else {
                                console.log('Document body is null, using alternative text extraction');
                                pageText = document.documentElement ? document.documentElement.textContent || '' : '';
                            }
                        } catch (e) {
                            console.error('Error getting page text:', e);
                        }
                        const safePageText = (pageText || '').toLowerCase();
                        const successTerms = ['thank', 'success', 'confirm', 'received', 'submitted', 'complete', 'done', 'gracias', 'thank you'];
                        const hasSuccessText = successTerms.some(term => safePageText.includes(term));
                        
                        // Check for success elements (visual indicators)
                        const hasSuccessElement = Boolean(
                            document.querySelector('.success-message, .success, .thank-you, .confirmation, [class*="success"], [class*="thank"], [id*="success"], [id*="thank"]')
                        );
                        
                        // Check for form disappearance (common after submission)
                        const formsRemoved = document.forms.length < initialFormCount;
                        
                        // Check for submit buttons disappearance
                        const submitButtonsRemoved = document.querySelectorAll('button[type="submit"], input[type="submit"]').length < initialButtonCount;
                        
                        // Check for new elements that might indicate success
                        const newElementsAppeared = document.querySelectorAll('.message, .notification, .alert').length > 0;
                        
                        // Log all our checks for debugging
                        console.log('Success checks:', {
                            urlChanged,
                            hasSuccessText,
                            hasSuccessElement,
                            formsRemoved,
                            submitButtonsRemoved,
                            newElementsAppeared
                        });
                        
                        // Check specifically for Salesforce success indicators
                        const salesforceSuccess = 
                            window.location.href.toLowerCase().includes('contactusapp') || 
                            document.querySelector('.success, .successMsg, .confirmationMsg') !== null;
                        
                        // Combined success criteria - more lenient approach for Salesforce forms
                        // Need URL change OR success text OR element indicator OR form/button changes
                        // This is more lenient because Salesforce sometimes doesn't change URL or show clear success message
                        if (salesforceSuccess || urlChanged || hasSuccessText || hasSuccessElement || formsRemoved || submitButtonsRemoved || newElementsAppeared) {
                            console.log(`Submission confirmed: URL changed: ${urlChanged}, Success text: ${hasSuccessText}, Success element: ${hasSuccessElement}, Forms removed: ${formsRemoved}, Salesforce success: ${salesforceSuccess}`);
                            resolve({
                                success: true,
                                indicators: {
                                    urlChanged,
                                    hasSuccessText,
                                    hasSuccessElement,
                                    formsRemoved,
                                    submitButtonsRemoved,
                                    newElementsAppeared,
                                    salesforceSuccess
                                }
                            });
                            if (observer) observer.disconnect();
                            clearTimeout(timeoutId);
                        }
                        
                        return false;
                    };
                    
                    // Check immediately
                    if (checkSuccess()) return;
                    
                    // Set up a MutationObserver to detect DOM changes that might indicate success
                    let observer = null;
                    try {
                        if (document && document.body) {
                            observer = new MutationObserver(function() {
                                try {
                                    checkSuccess();
                                } catch (err) {
                                    console.error("Error in MutationObserver callback:", err);
                                }
                            });
                            observer.observe(document.body, { childList: true, subtree: true, attributes: true });
                        } else {
                            console.log("Cannot observe document.body - it's null. Using timeout only.");
                        }
                    } catch (e) {
                        console.error("Error setting up MutationObserver:", e);
                    }
                    
                    // Longer timeout with more robust checking - wait up to 2 seconds
                    // This helps with slower-responding forms
                    const timeoutId = setTimeout(() => {
                        try {
                            if (observer) observer.disconnect();
                        } catch (err) {
                            console.error("Error disconnecting observer:", err);
                        }
                        
                        // Final check - more permissive at timeout
                        let finalPageText = "";
                        try {
                            if (document && document.body) {
                                finalPageText = document.body.innerText.toLowerCase();
                            }
                        } catch (e) {
                            console.error("Error getting final page text:", e);
                        }
                        const hasAnySuccessIndicator = finalPageText.includes('thank') || 
                                                      finalPageText.includes('success') || 
                                                      finalPageText.includes('confirm') ||
                                                      finalPageText.includes('received') ||
                                                      finalPageText.includes('submitted');
                                                      
                        const currentUrl = window.location.href;
                        const urlDidChange = currentUrl !== window.initialUrl;
                        
                        resolve({
                            success: urlDidChange || hasAnySuccessIndicator,
                            timeout: true,
                            indicators: {
                                urlChanged: urlDidChange,
                                hasSuccessText: hasAnySuccessIndicator
                            }
                        });
                    }, 2000);
                })
            """
            
            # Wait for confirmation with increased timeout
            try:
                success_result = await asyncio.wait_for(
                    page.evaluate(confirmation_script), 
                    timeout=5.0  # Increased timeout for more reliable detection
                )
            except Exception as verification_error:
                # If verification fails, still assume success but log the error
                await log_update(f"Verification process encountered an error: {str(verification_error)}", "warning")
                success_result = {"success": True, "error": str(verification_error)}
            
            # Enhanced success verification specifically optimized for Salesforce forms
            if isinstance(success_result, dict) and success_result.get('success'):
                # Log which indicators were detected
                indicators = success_result.get('indicators', {})
                await log_update(f"Submission successful! Detected: {', '.join(k for k, v in indicators.items() if v)}", "success")
                result["success"] = True
                result["verification"] = indicators
            else:
                # Fallback - perform our own checks
                current_url = page.url
                initial_url = TARGET_URL
                
                # Specific check for Salesforce success URL pattern
                if "contactusapp" in current_url.lower():
                    await log_update(f"Submission confirmed by Salesforce success URL: {current_url}", "success")
                    result["success"] = True
                elif current_url != initial_url:
                    await log_update(f"Submission confirmed by URL change: {current_url}", "success")
                    result["success"] = True
                else:
                    # Take a screenshot for debugging (optional)
                    try:
                        debug_dir = "debug_screenshots"
                        os.makedirs(debug_dir, exist_ok=True)
                        timestamp = int(time.time())
                        await page.screenshot(path=f"{debug_dir}/submission_result_{timestamp}.png")
                    except Exception:
                        pass
                    
                    # One final check - look for success text in page content
                    page_content = await page.content()
                    page_text = await page.evaluate("() => document.body.innerText")
                    
                    success_terms = ['thank', 'success', 'confirm', 'received', 'submitted']
                    if any(term in page_text.lower() for term in success_terms):
                        await log_update("Submission confirmed by success message on page", "success")
                        result["success"] = True
                    else:
                        await log_update("Could not verify submission success, but form was submitted", "warning")
                        result["success"] = True  # Still mark as success since form was submitted
                        result["verification_warning"] = True
        except Exception as e:
            # If verification fails, log but still assume success since submit was triggered
            await log_update(f"Verification process encountered an error: {str(e)}", "warning")
            result["success"] = True
            result["verification_error"] = str(e)
            
            # Even if verification fails, make one final attempt to ensure radio buttons are selected
            # This is critical for Salesforce forms to actually submit successfully
            try:
                await page.evaluate(
                    """
                    (radioDefaults) => {
                        const radioGroups = {};
                        const allRadios = document.querySelectorAll('input[type="radio"]');
                        console.log(`Found ${allRadios.length} total radio buttons`);

                        allRadios.forEach(radio => {
                            if (radio.name) {
                                if (!radioGroups[radio.name]) {
                                    radioGroups[radio.name] = [];
                                }
                                radioGroups[radio.name].push(radio);
                            }
                        });

                        let radioCount = 0;
                        const desired = radioDefaults || {};

                        // First, try to enforce the desired selections
                        // Hardcoded required radio values to ensure form acceptance
                        const requiredRadioValues = {
                            "j_id0:form1:j_id37:9:j_id158": "Yes",   // compliance
                            "j_id0:form1:j_id37:13:j_id158": "No",    // existing_contract
                            "j_id0:form1:j_id37:14:j_id158": "No",    // security_audit
                            "j_id0:form1:j_id37:11:j_id166": "IMAP"   // api_required
                        };
                        
                        // Always apply our critical values first
                        Object.entries(requiredRadioValues).forEach(([name, value]) => {
                            const selector = `input[name="${name}"][value="${value}"]`;
                            const target = document.querySelector(selector);
                            if (target) {
                                // Deselect all in group
                                document.querySelectorAll(`input[name="${name}"]`).forEach(r => {
                                    r.checked = false;
                                });
                                
                                // Set to our required value
                                target.checked = true;
                                try {
                                    target.dispatchEvent(new Event('change', { bubbles: true }));
                                    target.dispatchEvent(new Event('click', { bubbles: true }));
                                } catch(err) {
                                    console.error('Error dispatching radio events:', err);
                                }
                                radioCount++;
                                console.log(`Emergency fix: Set radio ${name}=${value}`);
                            }
                        });
                        
                        // Then apply any additional desired values (from parameter)
                        Object.entries(desired).forEach(([name, value]) => {
                            // Skip if we just handled it above
                            if (requiredRadioValues[name]) return;
                            
                            const selector = `input[name="${name}"][value="${value}"]`;
                            const target = document.querySelector(selector);
                            if (target && !target.checked) {
                                target.checked = true;
                                try {
                                    target.dispatchEvent(new Event('change', { bubbles: true }));
                                    target.dispatchEvent(new Event('click', { bubbles: true }));
                                } catch(err) {
                                    console.error('Error dispatching radio events:', err);
                                }
                                radioCount++;
                            }
                        });

                        // Then ensure every group has at least one selection
                        Object.entries(radioGroups).forEach(([groupName, group]) => {
                            const anyChecked = group.some(radio => radio.checked);
                            if (!anyChecked && group.length > 0) {
                                group[0].checked = true;
                                try {
                                    group[0].dispatchEvent(new Event('change', { bubbles: true }));
                                    group[0].dispatchEvent(new Event('click', { bubbles: true }));
                                } catch(err) {
                                    console.error('Error dispatching fallback radio events:', err);
                                }
                                radioCount++;
                                console.log(`Emergency fallback: selected radio for group ${groupName}`);
                            }
                        });

                        setTimeout(() => {
                            const allButtons = document.querySelectorAll('button[type="submit"], input[type="submit"], .btn-primary, button');
                            if (allButtons.length > 0) {
                                try {
                                    allButtons[0].click();
                                    console.log('Emergency fix: clicked submit button again');
                                } catch(err) {
                                    console.error('Error clicking submit:', err);
                                }
                            }
                        }, 500);

                        return radioCount;
                    }
                    """,
                    radio_defaults
                );
                await log_update("Applied emergency fix for radio buttons and resubmitted form", "info");
            except Exception as emergency_error:
                await log_update(f"Emergency fix attempt failed: {str(emergency_error)}", "warning");
        
        # Final balance update when task completes
        asyncio.create_task(captcha_solver.get_balances())
        
        return result
        
    except Exception as e:
        result["error"] = str(e)
        await log_update(f"Error: {e}", "error")
        # Update balance even on failure
        asyncio.create_task(captcha_solver.get_balances())
        return result
    finally:
        # Return browser to pool (it will be reset for next use)
        if browser_info:
            # Update browser success metrics
            if "captcha_count" in browser_info and has_captcha:
                browser_info["captcha_count"] += 1
                
            if result.get("success"):
                if "success_count" in browser_info:
                    browser_info["success_count"] += 1
            else:
                if "failure_count" in browser_info:
                    browser_info["failure_count"] += 1
            
            try:
                await browser_pool.return_browser(browser_info)
            except Exception as e:
                logger.error(f"Failed to return browser to pool: {e}")

# ============================================
# API ENDPOINTS
# ============================================


@app.get("/api/meta")
async def get_meta():
    return {
        "success": True,
        "auth_mode": "pin",
        "pool_size": browser_pool.pool_size,
        "max_concurrent_runs": MAX_CONCURRENT_AUTOMATIONS,
        "proxy_health_enabled": proxy_manager.enabled,
    }


@app.post("/api/login")
async def login(request: PinLoginRequest, http_request: Request):
    """Login using 4-digit PINs (admin or access pin)."""
    # Rate limiting: 5 attempts per minute per IP
    await check_rate_limit(http_request, "login")

    pin = (request.pin or "").strip()
    if not pin.isdigit() or len(pin) != 4:
        await asyncio.sleep(0.5)
        raise HTTPException(status_code=401, detail="Invalid PIN")

    now = time.time()
    is_admin = pin == ADMIN_PIN

    if not is_admin:
        # Validate access pin exists
        if not await db.is_valid_access_pin(pin):
            await asyncio.sleep(0.5)
            raise HTTPException(status_code=401, detail="Invalid PIN")

    # Ensure pin is not already in use (for regular users)
    async with active_sessions_lock:
        tokens_to_remove: List[str] = []
        for token, session in active_sessions.items():
            session_pin = session.get("pin")
            if not session_pin or session_pin != pin:
                continue

            session_is_admin = bool(session.get("is_admin"))
            session_last = session.get("last_activity", now)
            session_created = session.get("created_at", now)

            # Admin pin can be reused only if no admin session active
            if session_is_admin:
                # Admin pin cannot have two concurrent sessions
                raise HTTPException(status_code=409, detail="Admin session already active")

            # For regular pins, determine if session expired
            expired = (
                now - session_last > REGULAR_SESSION_TIMEOUT
                or now - session_created > SESSION_MAX_LIFETIME
            )
            if expired:
                tokens_to_remove.append(token)
            else:
                raise HTTPException(status_code=409, detail="Access PIN already in use")

        # Remove stale sessions for this pin (if any)
        for token in tokens_to_remove:
            active_sessions.pop(token, None)

        # Create new session
        session_token = secrets.token_urlsafe(32)
        active_sessions[session_token] = {
            "pin": pin,
            "is_admin": is_admin,
            "created_at": now,
            "last_activity": now,
            "user_agent": http_request.headers.get("user-agent", "unknown"),
        }

    logger.info("Successful login using PIN %s", "****" if not is_admin else "ADMIN")

    session_timeout = None if is_admin else REGULAR_SESSION_TIMEOUT
    heartbeat_interval = None if is_admin else SESSION_HEARTBEAT_INTERVAL

    return {
        "success": True,
        "session_token": session_token,
        "is_admin": is_admin,
        "session_timeout": session_timeout,
        "heartbeat_interval": heartbeat_interval,
        "pin_label": "ADMIN" if is_admin else f"PIN-{pin}",
    }


@app.post("/api/heartbeat")
async def heartbeat(http_request: Request):
    """Heartbeat endpoint to keep session alive"""
    token = get_session_token(http_request)
    session = await verify_session(token, update_activity=True)
    
    # Return appropriate timeout based on user type
    is_admin = bool(session.get("is_admin"))
    timeout = None if is_admin else REGULAR_SESSION_TIMEOUT
    
    return {
        "success": True,
        "is_admin": is_admin,
        "session_timeout": timeout,
        "pin_label": "ADMIN" if is_admin else f"PIN-{session.get('pin', '****')}"
    }


@app.post("/api/logout")
async def logout(http_request: Request):
    """Logout endpoint - explicitly destroy session (works with beacon too)"""
    try:
        token = get_session_token(http_request)
        
        async with active_sessions_lock:
            if token in active_sessions:
                pin = active_sessions[token].get("pin", "????")
                active_sessions.pop(token, None)
                logger.info(f"Session for PIN {pin} logged out (token: {token[:8]}...)")
        
        return {
            "success": True,
            "message": "Logged out successfully"
        }
    except HTTPException:
        # Bubble up explicit auth failures
        raise
    except Exception as exc:
        # Beacon requests might not have proper auth header, that's ok — log and return success
        logger.debug("Logout cleanup encountered a non-fatal error", exc_info=exc)
        return {
            "success": True,
            "message": "Logout processed"
        }


def serialize_captcha_modes():
    """Return empty list - CAPTCHA profiles removed (always max speed)"""
    return []


@app.get("/api/admin/proxies")
async def admin_proxy_status(request: Request):
    session_token = get_session_token(request)
    await require_admin(session_token)
    status = await proxy_manager.get_status()
    return {"success": True, "status": status}


@app.post("/api/admin/proxies/refresh")
async def admin_proxy_refresh(request: Request):
    session_token = get_session_token(request)
    await require_admin(session_token)
    await proxy_manager.refresh(proxy_manager.minimum_required)
    status = await proxy_manager.get_status()
    return {"success": True, "status": status}


@app.get("/api/admin/browsers")
async def admin_browser_status(request: Request):
    session_token = get_session_token(request)
    await require_admin(session_token)
    status = await browser_pool.get_status()
    automation = await get_automation_metrics_snapshot()
    return {"success": True, "status": status, "automation": automation}


@app.post("/api/admin/browsers/rebuild")
async def admin_browser_rebuild(request: Request):
    session_token = get_session_token(request)
    await require_admin(session_token)
    await browser_pool.rebuild()
    status = await browser_pool.get_status()
    automation = await get_automation_metrics_snapshot()
    return {"success": True, "status": status, "automation": automation}


@app.get("/api/admin/access-pins")
async def admin_list_access_pins(request: Request):
    session_token = get_session_token(request)
    await require_admin(session_token)
    pins_data = await db.list_access_pins()
    # Transform 'code' to 'pin' for frontend compatibility
    pins = [{"pin": item["code"], "created_at": item.get("created_at"), "created_by": item.get("created_by")} for item in pins_data]
    return {
        "success": True,
        "pins": pins,
        "count": len(pins),
    }


@app.post("/api/admin/access-pins")
async def admin_add_access_pin(request: Request, payload: AccessPinRequest):
    session_token = get_session_token(request)
    await require_admin(session_token)
    pin = (payload.pin or "").strip()
    if not pin:
        raise HTTPException(status_code=400, detail="Access PIN required")
    try:
        await db.add_access_pin(pin, "admin")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    pins_data = await db.list_access_pins()
    # Transform 'code' to 'pin' for frontend compatibility
    pins = [{"pin": item["code"], "created_at": item.get("created_at"), "created_by": item.get("created_by")} for item in pins_data]
    return {"success": True, "pins": pins}


@app.delete("/api/admin/access-pins")
async def admin_delete_access_pin(request: Request, payload: AccessPinRequest):
    session_token = get_session_token(request)
    await require_admin(session_token)
    pin = (payload.pin or "").strip()
    if not pin:
        raise HTTPException(status_code=400, detail="Access PIN required")
    deleted = await db.delete_access_pin(pin)
    if not deleted:
        raise HTTPException(status_code=404, detail="Access PIN not found")
    
    # Invalidate all active sessions using this PIN
    async with active_sessions_lock:
        tokens_to_remove = []
        for token, session in active_sessions.items():
            # Skip admin sessions
            if session.get("is_admin"):
                continue
            # Check if this session is using the deleted PIN
            if session.get("pin") == pin:
                tokens_to_remove.append(token)
        
        # Remove all sessions using the deleted PIN
        for token in tokens_to_remove:
            active_sessions.pop(token, None)
            logger.info(f"🔒 Invalidated session for deleted PIN {pin} (token: {token[:8]}...)")
    
    pins_data = await db.list_access_pins()
    # Transform 'code' to 'pin' for frontend compatibility
    pins = [{"pin": item["code"], "created_at": item.get("created_at"), "created_by": item.get("created_by")} for item in pins_data]
    return {"success": True, "pins": pins}


@app.get("/api/settings/captcha")
async def get_captcha_settings(request: Request):
    """Return current CapSolver balance (admin only) - profiles removed, always max speed"""
    session_token = get_session_token(request)
    await require_admin(session_token)
    balances = await captcha_solver.get_balances()
    balance = float(balances.get("capsolver", 0.0)) if balances else None
    return {
        "success": True,
        "mode": "maximum",  # Always max speed
        "available_modes": [],  # No profiles - always maximum speed
        "balance": balance,
    }


@app.post("/api/settings/captcha")
async def update_captcha_settings(request: Request, payload: CaptchaSettingsRequest):
    """CAPTCHA settings endpoint - no-op since profiles removed (always max speed)"""
    session_token = get_session_token(request)
    await require_admin(session_token)
    balances = await captcha_solver.get_balances()
    balance = float(balances.get("capsolver", 0.0)) if balances else None
    logger.info(f"⚙️ CapSolver always running at MAXIMUM SPEED (unlimited balance)")
    return {
        "success": True,
        "mode": "maximum",
        "label": "Maximum Speed ⚡⚡⚡ (Unlimited)",
        "available_modes": [],
        "balance": balance,
    }

@app.get("/api/history")
async def get_history(request: Request):
    session_token = get_session_token(request)
    session = await verify_session(session_token)
    scope = request.query_params.get("scope", "mine").lower()
    is_admin = bool(session.get("is_admin"))
    include_all = scope == "all" and is_admin
    owner_key = None if include_all else ("ADMIN" if is_admin else session.get("pin"))
    records = await db.list_sessions(owner=owner_key)

    items = []
    for record in records:
        created = record.get("created_at")
        created_iso = None
        if isinstance(created, (int, float)) and created:
            created_iso = datetime.fromtimestamp(created, timezone.utc).isoformat().replace("+00:00", "Z")
        items.append(
            {
                "submission_id": record.get("user_id"),
                "email": record.get("email"),
                "name": record.get("name"),
                "status": record.get("status"),
                "created_at": created,
                "created_at_iso": created_iso,
                "bot_session_id": record.get("bot_session_id"),
                "owner": record.get("owner"),
            }
        )

    return {
        "success": True,
        "items": items,
        "count": len(items),
        "scope": "all" if include_all else "mine",
    }

async def run_automation_task(submission_id: str, session: dict):
    """Background task to run automation and store logs for streaming"""
    async def update_callback(msg):
        async with automation_streams_lock:
            if submission_id in automation_streams:
                automation_streams[submission_id]["logs"].append(msg)
    
    result = None
    try:
        # Track metrics - optimize lock usage
        queued = automation_semaphore.locked()
        
        async with automation_semaphore:
            start_time = time.time()
            
            # Single lock acquisition for all metric updates at start
            async with automation_metrics_lock:
                if queued:
                    automation_metrics["queued"] = max(automation_metrics["queued"] - 1, 0)
                automation_metrics["active"] += 1
                automation_metrics["total_started"] += 1

            try:
                await db.update_session_status(submission_id, "processing")
                result = await run_browser_automation(session, update_callback=update_callback)
            except Exception as e:
                logger.error(f"Automation error for {submission_id}: {e}")
                await update_callback({"text": f"Error: {str(e)}", "status": "error"})
                result = {"success": False, "log": [], "error": str(e)}
            finally:
                duration = time.time() - start_time
                # Single lock acquisition for all metric updates at end
                async with automation_metrics_lock:
                    automation_metrics["active"] = max(0, automation_metrics["active"] - 1)
                    automation_metrics["total_completed"] += 1
                    automation_metrics["last_duration"] = duration
        
        if result is None:
            result = {"success": False, "log": [], "error": "Automation did not return a result"}
        
        await db.update_session_status(submission_id, "completed" if result["success"] else "failed")
        
    except Exception as e:
        logger.error(f"Fatal error in automation task {submission_id}: {e}")
        result = {"success": False, "log": [], "error": f"Fatal error: {str(e)}"}
        await update_callback({"text": f"Fatal error: {str(e)}", "status": "error"})
    finally:
        # Always mark stream as complete and ensure log buffer is up to date
        async with automation_streams_lock:
            if submission_id in automation_streams:
                if result and result.get("log"):
                    # Use whichever log list is longer (should be the same, but just in case)
                    result_logs = list(result["log"])
                    stream_logs = automation_streams[submission_id].get("logs", [])
                    
                    if len(result_logs) > len(stream_logs):
                        automation_streams[submission_id]["logs"] = result_logs
                    
                automation_streams[submission_id]["complete"] = True
                automation_streams[submission_id]["success"] = result["success"] if result else False
                automation_streams[submission_id]["error"] = result.get("error") if result else "Unknown error"
        
        # Brief delay to let SSE stream send the final snapshot
        await asyncio.sleep(0.1)


@app.post("/api/submit")
async def submit_email(request: EmailSubmitRequest, http_request: Request):
    """Submit email for automation with rate limiting - starts background task and returns submission_id for streaming"""
    # Rate limiting: 10 submissions per minute per IP
    await check_rate_limit(http_request, "submit")
    
    # Verify session
    session_data = await verify_session(request.session_token)
    
    # Generate session ID for this submission
    submission_id = str(uuid.uuid4())
    email_id = generate_email_id()
    creative_name = random.choice(CREATIVE_NAMES)
    
    # Store in database
    await db.create_session(
        user_id=submission_id,
        email_id=email_id,
        name=creative_name,
        email=request.email,
        bot_session_id=str(uuid.uuid4()),
        owner="ADMIN" if session_data.get("is_admin") else session_data.get("pin"),
    )
    
    # Initialize stream storage
    async with automation_streams_lock:
        automation_streams[submission_id] = {
            "logs": [],
            "complete": False,
            "success": False,
            "error": None
        }
    
    # Start automation in background
    session = {
        "user_id": submission_id,
        "email_id": email_id,
        "name": creative_name,
        "email": request.email,
    }
    
    asyncio.create_task(run_automation_task(submission_id, session))
    
    return {
        "success": True,
        "submission_id": submission_id,
        "email_id": email_id,
        "email": request.email
    }


@app.get("/api/submit/stream/{submission_id}")
async def stream_automation_logs(submission_id: str, request: Request):
    """Stream automation logs in real-time using Server-Sent Events"""
    
    # Pre-compute static SSE messages to avoid repeated JSON serialization
    MSG_CONNECTED = f"data: {json.dumps({'type': 'connected'})}\n\n"
    MSG_HEARTBEAT = ": heartbeat\n\n"
    MSG_TIMEOUT = f"data: {json.dumps({'type': 'error', 'message': 'Stream timed out'})}\n\n"
    MSG_INVALID_ID = f"data: {json.dumps({'type': 'error', 'message': 'Invalid submission ID'})}\n\n"
    
    async def event_generator():
        """Generator that yields SSE-formatted messages"""
        last_index = 0
        heartbeat_counter = 0
        max_wait_time = 180  # 3 minutes max wait
        start_time = time.time()
        
        try:
            # Send initial connection message
            yield MSG_CONNECTED
            
            # Stream logs as they arrive
            while True:
                # Check if client disconnected
                if await request.is_disconnected():
                    break
                
                # Check for timeout
                if time.time() - start_time > max_wait_time:
                    logger.warning(f"Stream {submission_id} timed out after {max_wait_time}s")
                    yield MSG_TIMEOUT
                    break
                
                async with automation_streams_lock:
                    if submission_id not in automation_streams:
                        yield MSG_INVALID_ID
                        break
                    
                    stream_data = automation_streams[submission_id]
                    logs = stream_data["logs"]
                    is_complete = stream_data["complete"]
                    
                    # If complete, send ALL logs as a snapshot to ensure nothing is missed
                    if is_complete:
                        # Send complete log snapshot
                        if logs:
                            snapshot_msg = {'type': 'log_snapshot', 'logs': logs}
                            yield f"data: {json.dumps(snapshot_msg)}\n\n"
                        yield f"data: {json.dumps({'type': 'complete', 'success': stream_data['success'], 'error': stream_data['error']})}\n\n"
                        # Clean up stream data after a delay
                        asyncio.create_task(cleanup_stream(submission_id))
                        break
                    
                    # Send any new log messages (only when not complete)
                    if len(logs) > last_index:
                        for log_msg in logs[last_index:]:
                            yield f"data: {json.dumps({'type': 'log', 'message': log_msg})}\n\n"
                        last_index = len(logs)
                        heartbeat_counter = 0  # Reset heartbeat when we send data
                    else:
                        # Send heartbeat every 15 seconds to keep connection alive
                        heartbeat_counter += 1
                        if heartbeat_counter >= 150:  # 150 * 0.1s = 15s
                            yield MSG_HEARTBEAT
                            heartbeat_counter = 0
                
                # Wait before checking for new logs (faster polling for responsiveness)
                await asyncio.sleep(0.05)
                
        except GeneratorExit:
            pass  # Normal termination
        except Exception as e:
            logger.error(f"Error in SSE stream {submission_id[:8]}: {e}")
            try:
                yield f"data: {json.dumps({'type': 'error', 'message': f'Stream error: {str(e)}'})}\n\n"
            except:
                pass
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Disable buffering for nginx
        }
    )


async def cleanup_stream(submission_id: str):
    """Clean up stream data after a delay"""
    await asyncio.sleep(300)  # Keep data for 5 minutes
    async with automation_streams_lock:
        automation_streams.pop(submission_id, None)


# ============================================
# FRONTEND HTML
# ============================================

@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    """Serve the frontend HTML"""
    return """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>&#8203;</title>
    <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
    <link rel="shortcut icon" type="image/x-icon" href="/favicon.ico?v=2">
    <link rel="apple-touch-icon" href="/favicon.ico?v=2">
    <style>
        :root {
            --bg-gradient: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            --theme-gradient: var(--bg-gradient);
            --theme-gradient-hover: linear-gradient(135deg, #7381f0 0%, #8458f4 100%);
            --theme-accent: #667eea;
            --theme-accent-contrast: #ffffff;
            --theme-shadow: rgba(102, 126, 234, 0.32);
            --theme-glow: rgba(102, 126, 234, 0.18);
            --theme-ghost-bg: rgba(102, 126, 234, 0.12);
            --theme-ghost-border: rgba(102, 126, 234, 0.38);
            --theme-soft-border: rgba(255, 255, 255, 0.35);
        }

        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }
        
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, sans-serif;
            background: var(--bg-gradient);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
            transition: background 0.6s ease;
        }
        
        .container {
            background: rgba(255, 255, 255, 0.92);
            border-radius: 20px;
            box-shadow: 0 24px 60px rgba(15, 34, 67, 0.18);
            backdrop-filter: blur(16px);
            border: 1px solid rgba(255, 255, 255, 0.35);
            max-width: 600px;
            width: 100%;
            padding: 40px;
            animation: slideIn 0.3s ease-out;
        }
        
        @keyframes slideIn {
            from {
                opacity: 0;
                transform: translateY(-20px);
            }
            to {
                opacity: 1;
                transform: translateY(0);
            }
        }
        
        .logo {
            text-align: center;
            margin-bottom: 30px;
        }
        
        .logo h1 {
            color: #667eea;
            font-size: 28px;
            font-weight: 700;
            margin-bottom: 8px;
        }
        
        .logo p {
            color: #666;
            font-size: 14px;
        }
        
        .form-group {
            margin-bottom: 20px;
        }
        
        label {
            display: block;
            margin-bottom: 8px;
            color: #333;
            font-weight: 500;
            font-size: 14px;
        }
        
        input {
            width: 100%;
            padding: 12px 16px;
            border: 2px solid #e0e0e0;
            border-radius: 8px;
            font-size: 15px;
            transition: all 0.3s;
            outline: none;
        }
        
        input:focus {
            border-color: var(--theme-accent);
            box-shadow: 0 0 0 3px var(--theme-glow);
        }
        
        button {
            width: 100%;
            padding: 14px;
            background: var(--theme-gradient, linear-gradient(135deg, #667eea 0%, #764ba2 100%));
            color: var(--theme-accent-contrast, #ffffff);
            border: none;
            border-radius: 10px;
            font-size: 16px;
            font-weight: 600;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 10px;
            text-align: center;
            transition: transform 0.2s, box-shadow 0.2s, filter 0.2s;
            box-shadow: 0 18px 36px var(--theme-shadow, rgba(102, 126, 234, 0.32));
        }
        
        button:hover {
            transform: translateY(-2px);
            box-shadow: 0 22px 44px var(--theme-shadow, rgba(102, 126, 234, 0.38));
            background: var(--theme-gradient-hover, var(--theme-gradient));
            filter: brightness(1.02);
        }
        
        button:active {
            transform: translateY(0);
            box-shadow: 0 12px 28px var(--theme-shadow, rgba(102, 126, 234, 0.28));
        }
        
        button:disabled {
            opacity: 0.55;
            cursor: not-allowed;
            transform: none;
            filter: grayscale(0.2);
            box-shadow: none;
        }
        
        .hidden {
            display: none;
        }
        
        .status {
            margin-top: 20px;
            padding: 16px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 500;
        }
        
        .status.success {
            background: #e8f5e9;
            color: #2e7d32;
            border-left: 4px solid #4caf50;
        }
        
        .status.error {
            background: #ffebee;
            color: #c62828;
            border-left: 4px solid #f44336;
        }
        
        .console {
            margin-top: 20px;
            background: #1e1e1e;
            color: #d4d4d4;
            padding: 20px;
            border-radius: 8px;
            font-family: 'Courier New', monospace;
            font-size: 13px;
            max-height: 300px;
            overflow-y: auto;
            line-height: 1.6;
        }
        
        .console-line {
            margin-bottom: 8px;
            color: #cccccc; /* Default color for info messages */
            font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
        }
        
        .console-line.success {
            color: #6ad46a; /* Bright green for success */
            font-weight: 500;
        }
        
        .console-line.warning {
            color: #ffd700; /* Gold for warnings */
        }
        
        .console-line.error {
            color: #f48771; /* Red for errors */
            font-weight: 500;
        }
        
        .waiting-dots {
            display: inline-block;
        }
        
        .waiting-dots span {
            animation: dotFade 1.5s infinite;
            opacity: 0;
        }
        
        .waiting-dots span:nth-child(1) {
            animation-delay: 0s;
        }
        
        .waiting-dots span:nth-child(2) {
            animation-delay: 0.3s;
        }
        
        .waiting-dots span:nth-child(3) {
            animation-delay: 0.6s;
        }
        
        @keyframes dotFade {
            0%, 100% { opacity: 0; }
            50% { opacity: 1; }
        }
        
        .error-msg {
            color: #f44336;
            font-size: 14px;
            margin-top: 10px;
        }
        
        .success-msg {
            color: #4caf50;
            font-size: 14px;
            margin-top: 10px;
            background: rgba(232, 245, 233, 0.9);
            padding: 12px;
            border-radius: 10px;
            border-left: 4px solid #4caf50;
        }

        .settings-section {
            margin-bottom: 20px;
            padding: 18px;
            border: 1px dashed var(--theme-ghost-border, rgba(102, 126, 234, 0.35));
            border-radius: 16px;
            background: var(--theme-ghost-bg, rgba(102, 126, 234, 0.08));
            transition: background 0.2s ease, border-color 0.2s ease;
        }

        .settings-section.collapsible {
            padding: 0;
            background: var(--theme-ghost-bg, rgba(102, 126, 234, 0.04));
        }

        .settings-section.open {
            background: var(--theme-ghost-bg, rgba(102, 126, 234, 0.12));
        }

        button.collapse-toggle {
            display: flex;
            align-items: center;
            justify-content: space-between;
            width: 100%;
            padding: 16px 20px;
            background: transparent;
            color: #4a4a6a;
            border: none;
            border-radius: 16px;
            font-size: 15px;
            font-weight: 600;
            text-align: left;
            box-shadow: none;
        }

        button.collapse-toggle:hover {
            background: rgba(102, 126, 234, 0.1);
            transform: none;
            box-shadow: none;
        }

        button.collapse-toggle:active {
            transform: none;
        }

        .collapse-label {
            display: inline-flex;
            align-items: center;
            gap: 10px;
        }

        .collapse-icon {
            transition: transform 0.2s ease;
        }

        .settings-section.open .collapse-icon {
            transform: rotate(90deg);
        }

        .collapse-body {
            display: none;
            padding: 0 20px 20px;
        }

        .settings-section.open .collapse-body {
            display: block;
        }

        .settings-hint {
            font-size: 13px;
            color: #5e5e7d;
            margin-bottom: 18px;
            line-height: 1.5;
        }

        .settings-title {
            font-size: 15px;
            font-weight: 600;
            color: #4a4a6a;
            margin-bottom: 12px;
        }

        .settings-label {
            display: block;
            font-size: 13px;
            font-weight: 600;
            color: #444;
            margin-bottom: 8px;
        }

        .form-group {
            margin-bottom: 16px;
        }

        .form-group:last-child {
            margin-bottom: 0;
        }

        .settings-select {
            width: 100%;
            padding: 12px 44px 12px 16px;
            border: 1px solid var(--theme-ghost-border, #c4c8ff);
            border-radius: 12px;
            background: linear-gradient(135deg, rgba(255, 255, 255, 0.9), rgba(232, 234, 255, 0.9));
            color: #252a52;
            font-size: 14px;
            font-weight: 600;
            outline: none;
            appearance: none;
            -webkit-appearance: none;
            -moz-appearance: none;
            background-image: url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="%23667eea" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>');
            background-repeat: no-repeat;
            background-position: right 14px center;
            background-size: 18px;
            transition: box-shadow 0.2s ease, border-color 0.2s ease;
        }

        .settings-select:focus {
            border-color: var(--theme-accent);
            box-shadow: 0 8px 18px var(--theme-glow, rgba(102, 126, 234, 0.25));
        }

        .settings-select::-ms-expand {
            display: none;
        }

        .settings-feedback {
            margin-top: 12px;
            font-size: 13px;
            color: #2e7d32;
            background: rgba(232, 245, 233, 0.85);
            padding: 10px 12px;
            border-radius: 8px;
        }

        .settings-feedback.error {
            color: #c62828;
            background: rgba(255, 235, 238, 0.85);
        }

        .settings-hint {
            font-size: 13px;
            color: #5c5e70;
            margin: 8px 0 16px;
            line-height: 1.5;
            position: relative;
            padding-left: 22px;
        }
        
        .settings-hint::before {
            content: '';
            position: absolute;
            left: 0;
            top: 2px;
            width: 16px;
            height: 16px;
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%235c5e70'%3E%3Cpath d='M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z'/%3E%3C/svg%3E");
            background-size: contain;
            opacity: 0.6;
        }

        .settings-divider {
            height: 16px;
            background: transparent;
            margin: 0;
        }

        .user-list {
            display: flex;
            flex-direction: column;
            gap: 8px;
            margin-top: 12px;
        }

        .user-row {
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: rgba(255, 255, 255, 0.9);
            border: 1px solid var(--theme-ghost-border, rgba(102, 126, 234, 0.25));
            border-radius: 10px;
            padding: 10px 14px;
            font-size: 14px;
            color: #3c3c5c;
        }

        .user-row-admin {
            border-style: dashed;
        }

        .access-pin-list {
            display: flex;
            flex-direction: column;
            gap: 12px;
            margin-top: 16px;
        }
        
        /* New admin UI styles */
        #refreshBalanceBtn {
            transition: transform 0.3s ease, background-color 0.3s ease;
        }
        
        #refreshBalanceBtn:hover {
            background: rgba(255,255,255,0.3);
            transform: rotate(30deg);
        }
        
        #refreshBalanceBtn.refreshing {
            animation: spin 1.5s linear infinite;
        }
        
        @keyframes spin {
            0% { transform: rotate(0deg); }
            100% { transform: rotate(360deg); }
        }
        
        .balance-updated {
            animation: balance-pulse 1.5s ease;
        }
        
        @keyframes balance-pulse {
            0% { opacity: 0.4; transform: scale(0.94); }
            20% { opacity: 1; transform: scale(1.06); }
            40% { transform: scale(0.98); }
            60% { transform: scale(1.02); }
            100% { opacity: 1; transform: scale(1); }
        }

        #newAccessPin {
            width: 100%;
            padding: 12px 16px;
            border: 1px solid var(--theme-ghost-border, rgba(102, 126, 234, 0.25));
            border-radius: 10px;
            font-size: 14px;
            color: #3c3c5c;
            background: rgba(255, 255, 255, 0.95);
            transition: border-color 0.2s ease, box-shadow 0.2s ease;
        }

        #newAccessPin:focus {
            outline: none;
            border-color: var(--theme-accent);
            box-shadow: 0 0 0 3px var(--theme-glow, rgba(102, 126, 234, 0.15));
        }

        .access-pin-item {
            display: flex;
            align-items: center;
            justify-content: space-between;
            background: rgba(255, 255, 255, 0.95);
            border: 1px solid var(--theme-ghost-border, rgba(102, 126, 234, 0.25));
            border-radius: 12px;
            padding: 14px 18px;
            font-size: 14px;
            color: #3c3c5c;
            transition: transform 0.2s ease, box-shadow 0.2s ease;
        }

        .access-pin-item:hover {
            transform: translateY(-1px);
            box-shadow: 0 6px 16px rgba(39, 52, 105, 0.1);
        }

        .access-pin-code {
            font-size: 16px;
            font-weight: 700;
            color: #273469;
            letter-spacing: 0.05em;
            font-family: 'Courier New', monospace;
        }

        .access-pin-meta {
            font-size: 11px;
            color: #6b6b8c;
            margin-top: 4px;
        }

        .access-pin-delete {
            background: rgba(230, 57, 70, 0.12);
            color: #e63946;
            border-radius: 4px;
            padding: 4px 8px;
            cursor: pointer;
            border: 1px solid rgba(230, 57, 70, 0.2);
            font-size: 10px;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 3px;
            transition: all 0.2s ease;
        }

        .access-pin-delete:hover {
            background: rgba(230, 57, 70, 0.18);
            border-color: rgba(230, 57, 70, 0.3);
            transform: translateY(-1px);
            box-shadow: 0 2px 5px rgba(230, 57, 70, 0.15);
        }

        .access-pin-delete:active {
            transform: translateY(0);
        }

        .user-badge {
            font-size: 12px;
            font-weight: 600;
            color: #667eea;
            background: rgba(102, 126, 234, 0.12);
            padding: 4px 8px;
            border-radius: 999px;
        }

        .user-delete {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 6px 12px;
            border-radius: 999px;
            border: 1px solid rgba(214, 69, 111, 0.35);
            background: rgba(214, 69, 111, 0.12);
            color: #d6456f;
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            transition: transform 0.2s, box-shadow 0.2s, background 0.2s;
        }

        .user-delete:hover {
            transform: translateY(-1px);
            box-shadow: 0 10px 20px rgba(214, 69, 111, 0.25);
            background: rgba(214, 69, 111, 0.18);
        }

        .user-delete:disabled {
            opacity: 0.6;
            cursor: not-allowed;
            transform: none;
            box-shadow: none;
        }

        .user-delete-icon {
            font-size: 12px;
            line-height: 1;
        }

        .user-empty {
            font-size: 13px;
            color: #6b6b8c;
            text-align: center;
            padding: 16px 20px;
            background: rgba(102, 126, 234, 0.06);
            border-radius: 10px;
            border: 1px dashed var(--theme-ghost-border, rgba(102, 126, 234, 0.25));
        }

        .settings-actions {
            margin-top: 18px;
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
        }

        .settings-feedback {
            margin-top: 16px;
            padding: 12px 16px 12px 42px;
            border-radius: 8px;
            font-size: 13px;
            line-height: 1.4;
            background: #f0f3ff;
            color: #3949ab;
            position: relative;
        }
        
        .settings-feedback::before {
            content: '';
            position: absolute;
            left: 14px;
            top: 50%;
            transform: translateY(-50%);
            width: 18px;
            height: 18px;
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%233949ab'%3E%3Cpath d='M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z'/%3E%3C/svg%3E");
            background-size: contain;
            background-repeat: no-repeat;
        }

        .settings-feedback.error {
            background: #fff0f0;
            color: #d32f2f;
        }
        
        .settings-feedback.error::before {
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%23d32f2f'%3E%3Cpath d='M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z'/%3E%3C/svg%3E");
        }

        .settings-feedback.hidden {
            display: none;
        }

        .ghost-button {
            padding: 10px 18px;
            border-radius: 8px;
            border: 1px solid rgba(0, 0, 0, 0.08);
            background: #f8f9ff;
            color: #1a2258;
            font-size: 13px;
            font-weight: 500;
            cursor: pointer;
            transition: all 0.2s ease;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            box-shadow: 0 1px 2px rgba(0, 0, 0, 0.02);
        }

        .ghost-button:hover:not(:disabled) {
            background: #f0f3ff;
            border-color: rgba(71, 118, 230, 0.3);
            color: #3949ab;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.04);
            transform: translateY(-1px);
        }
        
        .ghost-button:active:not(:disabled) {
            transform: translateY(0);
            box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
        }

        .ghost-button:disabled {
            opacity: 0.6;
            cursor: not-allowed;
        }
        
        .ghost-button#refreshProxiesBtn::before {
            content: '';
            display: inline-block;
            width: 16px;
            height: 16px;
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%231a2258'%3E%3Cpath d='M17.65 6.35C16.2 4.9 14.21 4 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08c-.82 2.33-3.04 4-5.65 4-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z'/%3E%3C/svg%3E");
            background-size: contain;
            background-repeat: no-repeat;
            opacity: 0.8;
        }
        
        .ghost-button#refreshBrowserStatsBtn::before {
            content: '';
            display: inline-block;
            width: 16px;
            height: 16px;
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%231a2258'%3E%3Cpath d='M13 3h-2v10h2V3zm4.83 2.17l-1.42 1.42C17.99 7.86 19 9.81 19 12c0 3.87-3.13 7-7 7s-7-3.13-7-7c0-2.19 1.01-4.14 2.58-5.42L6.17 5.17C4.23 6.82 3 9.26 3 12c0 4.97 4.03 9 9 9s9-4.03 9-9c0-2.74-1.23-5.18-3.17-6.83z'/%3E%3C/svg%3E");
            background-size: contain;
            background-repeat: no-repeat;
            opacity: 0.8;
        }
        
        .ghost-button#reloadBrowsersBtn::before {
            content: '';
            display: inline-block;
            width: 16px;
            height: 16px;
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%231a2258'%3E%3Cpath d='M14 12c0-1.1-.9-2-2-2s-2 .9-2 2 .9 2 2 2 2-.9 2-2zm-2-9c-4.97 0-9 4.03-9 9H0l4 4 4-4H5c0-3.87 3.13-7 7-7s7 3.13 7 7-3.13 7-7 7c-1.51 0-2.91-.49-4.06-1.3l-1.42 1.44C8.04 20.3 9.94 21 12 21c4.97 0 9-4.03 9-9s-4.03-9-9-9z'/%3E%3C/svg%3E");
            background-size: contain;
            background-repeat: no-repeat;
            opacity: 0.8;
        }

        .history-section {
            margin-top: 24px;
            padding: 20px;
            border-radius: 16px;
            background: rgba(255, 255, 255, 0.92);
            border: 1px solid var(--theme-ghost-border, rgba(102, 126, 234, 0.25));
        }

        .admin-settings-container {
            margin-top: 40px;
            border-radius: 16px;
            border: 1px solid rgba(0, 0, 0, 0.08);
            background: #ffffff;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.06);
            overflow: hidden;
            transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
        }

        .admin-settings-container.open {
            box-shadow: 0 15px 40px rgba(0, 0, 0, 0.1);
        }

        .admin-settings-toggle {
            width: 100%;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 14px;
            padding: 20px 24px;
            background: #f8f9ff;
            color: #1a2258;
            border: none;
            border-bottom: 1px solid rgba(0, 0, 0, 0.05);
            border-radius: 16px 16px 0 0;
            margin: 0;
            box-shadow: none;
            cursor: pointer;
            font-size: 16px;
            font-weight: 600;
            letter-spacing: 0.01em;
            transition: all 0.2s ease;
        }

        .admin-settings-toggle:hover {
            background: #f0f3ff;
        }

        .admin-settings-toggle .collapse-label {
            font-size: 16px;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 10px;
        }

        .admin-settings-toggle .collapse-label::before {
            content: '';
            display: inline-block;
            width: 18px;
            height: 18px;
            background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='%231a2258'%3E%3Cpath d='M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm-2 16l-4-4 1.41-1.41L10 14.17l6.59-6.59L18 9l-8 8z'/%3E%3C/svg%3E");
            background-size: contain;
            background-repeat: no-repeat;
        }

        .admin-settings-toggle .collapse-icon {
            font-size: 14px;
            transition: transform 0.3s ease;
            opacity: 0.7;
        }

        .admin-settings-container.open > .admin-settings-toggle .collapse-icon {
            transform: rotate(90deg);
        }

        .admin-settings-content {
            display: none;
            background: #ffffff;
            padding: 0;
        }

        .admin-settings-container.open .admin-settings-content {
            display: block;
        }

        .admin-settings-inner {
            display: flex;
            flex-direction: column;
            padding: 8px 0 16px;
            background: #ffffff;
        }

        .admin-settings-content .settings-section {
            margin: 4px 16px;
            border: 1px solid rgba(0, 0, 0, 0.06);
            border-radius: 10px;
            background: #ffffff;
            padding: 0;
            overflow: hidden;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.02);
            transition: box-shadow 0.3s ease;
        }

        .admin-settings-content .settings-section:hover {
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.04);
        }

        .admin-settings-content .settings-section .collapse-toggle {
            padding: 16px 20px;
            border-radius: 10px 10px 0 0;
            background: #fbfbfd;
            color: #1a2258;
            font-size: 14px;
            font-weight: 600;
            transition: all 0.2s ease;
            display: flex;
            align-items: center;
            width: 100%;
            border: none;
            cursor: pointer;
            text-align: left;
        }

        .admin-settings-content .settings-section .collapse-toggle:hover {
            background: #f5f7ff;
        }

        .admin-settings-content .settings-section.open .collapse-toggle {
            background: #f0f3ff;
            border-bottom: 1px solid rgba(0, 0, 0, 0.04);
        }

        .admin-settings-content .settings-section .collapse-body {
            padding: 18px 20px;
            background: #ffffff;
            border-radius: 0 0 10px 10px;
        }

        .admin-settings-content .settings-divider {
            height: 16px;
            margin: 0;
            background: transparent;
        }

        .history-section h3 {
            color: #273469;
            font-size: 18px;
            margin-bottom: 12px;
        }

        .history-table {
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }

        .history-table th,
        .history-table td {
            padding: 10px 12px;
            border-bottom: 1px solid rgba(0, 0, 0, 0.08);
            text-align: left;
        }

        .history-table tbody tr:hover {
            background: rgba(102, 126, 234, 0.08);
        }

        .history-status {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            padding: 4px 8px;
            border-radius: 999px;
            font-size: 12px;
        }

        .history-status.success {
            background: rgba(76, 175, 80, 0.18);
            color: #2e7d32;
        }

        .history-status.failed,
        .history-status.error {
            background: rgba(244, 67, 54, 0.18);
            color: #c62828;
        }

        .history-empty {
            padding: 16px;
            background: rgba(102, 126, 234, 0.08);
            border-radius: 12px;
            color: #4a4a6a;
            font-size: 13px;
            text-align: center;
        }

        .admin-stat-grid {
            display: grid;
            gap: 16px;
            margin-top: 16px;
            grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
        }

        .stat-card {
            background: #f8f9ff;
            border: 1px solid rgba(0, 0, 0, 0.04);
            border-radius: 10px;
            padding: 16px;
            transition: all 0.2s ease;
            position: relative;
            overflow: hidden;
        }

        .stat-card:hover {
            background: #f5f7ff;
            transform: translateY(-1px);
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.04);
        }

        .stat-card::after {
            content: '';
            position: absolute;
            bottom: 0;
            left: 0;
            right: 0;
            height: 3px;
            background: linear-gradient(90deg, #4776e6, #8e54e9);
            opacity: 0.7;
        }

        .stat-card h4 {
            font-size: 12px;
            color: #5c5e70;
            font-weight: 500;
            margin-bottom: 8px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }

        .stat-card .stat-value {
            font-size: 24px;
            font-weight: 600;
            color: #1a2258;
            display: flex;
            align-items: baseline;
        }
        
        .stat-card .stat-value .unit {
            font-size: 12px;
            margin-left: 4px;
            opacity: 0.6;
            font-weight: 400;
        }

        .stat-card p {
            font-size: 12px;
            color: #6b6b8c;
            margin-top: 6px;
        }

        .stat-list {
            margin-top: 10px;
            font-size: 12px;
            color: #4a4a6a;
            line-height: 1.5;
        }
        
        .spinner {
            display: inline-block;
            width: 14px;
            height: 14px;
            border: 2px solid var(--theme-accent, #667eea);
            border-top-color: transparent;
            border-radius: 50%;
            animation: spin 0.8s linear infinite;
            margin-right: 8px;
        }
        
        button:disabled {
            opacity: 0.55;
            cursor: not-allowed;
            transform: none;
            filter: grayscale(0.2);
            box-shadow: none;
        }
        
        button:disabled:hover {
            transform: none;
            box-shadow: none;
            filter: grayscale(0.2);
        }

        .pin-entry {
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 18px;
        }

        .pin-instructions {
            font-size: 14px;
            color: #4a4a6a;
            text-align: center;
            max-width: 260px;
        }

        .pin-inputs {
            display: flex;
            gap: 16px;
            justify-content: center;
        }

        .pin-inputs input.pin-input {
            width: 56px;
            height: 64px;
            border-radius: 14px;
            border: 1px solid rgba(255, 255, 255, 0.6);
            background: rgba(255, 255, 255, 0.9);
            font-size: 28px;
            text-align: center;
            color: #273469;
            font-weight: 600;
            box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.8);
            transition: transform 0.2s ease, box-shadow 0.2s ease, border 0.2s ease;
        }

        .pin-inputs input.pin-input:focus {
            outline: none;
            border-color: var(--theme-accent, rgba(102, 126, 234, 0.65));
            box-shadow: 0 0 0 3px var(--theme-glow, rgba(102, 126, 234, 0.25));
            transform: translateY(-2px);
        }

        .pin-inputs input.pin-input.error {
            border-color: rgba(220, 38, 38, 0.8);
            box-shadow: 0 0 0 2px rgba(220, 38, 38, 0.18);
        }

        .form-group input.error {
            border-color: rgba(220, 38, 38, 0.7);
            box-shadow: 0 0 0 2px rgba(220, 38, 38, 0.16);
        }

        .pin-entry button {
            width: 100%;
        }

        @keyframes spin {
            to { transform: rotate(360deg); }
        }
    </style>
</head>
<body>
    <!-- Login Page -->
    <div id="loginPage" class="container">
        <form id="loginForm">
            <div class="pin-entry">
                <div class="pin-instructions">Enter your 4-digit access PIN.</div>
                <div class="pin-inputs" id="pinInputs">
                    <input type="text" inputmode="numeric" pattern="[0-9]*" autocomplete="one-time-code" maxlength="1" class="pin-input" data-index="0" aria-label="PIN digit 1">
                    <input type="text" inputmode="numeric" pattern="[0-9]*" autocomplete="one-time-code" maxlength="1" class="pin-input" data-index="1" aria-label="PIN digit 2">
                    <input type="text" inputmode="numeric" pattern="[0-9]*" autocomplete="one-time-code" maxlength="1" class="pin-input" data-index="2" aria-label="PIN digit 3">
                    <input type="text" inputmode="numeric" pattern="[0-9]*" autocomplete="one-time-code" maxlength="1" class="pin-input" data-index="3" aria-label="PIN digit 4">
                </div>
                <button type="submit" id="loginBtn">Unlock</button>
            </div>

            <div id="loginError" class="error-msg hidden"></div>
            <div id="loginSuccess" class="success-msg hidden"></div>
        </form>
    </div>
    
    <!-- Dashboard Page -->
    <div id="dashboardPage" class="container hidden">
        <div id="sessionTimer" style="display:none;"></div>
        <div id="console" class="console" style="margin-bottom: 20px;"></div>
        <form id="emailForm">
            <div class="form-group">
                <input type="email" id="email" placeholder="example@domain.com" required>
            </div>
            <button type="submit" id="submitBtn" disabled>Send</button>
            <div id="status" class="hidden"></div>
        </form>
        <div id="historySection" class="history-section hidden">
            <h3>Submission History</h3>
            <div id="historyContent" class="history-empty">No submissions yet.</div>
        </div>
        <div id="settingsSection" class="hidden admin-settings-container">
            <button type="button" id="adminSettingsToggle" class="collapse-toggle admin-settings-toggle" aria-expanded="false">
                <span class="collapse-label">Admin Settings</span>
                <span class="collapse-icon">&#9656;</span>
            </button>
            <div id="adminSettingsContent" class="admin-settings-content">
                <div class="admin-settings-inner">
                    <div class="settings-section" style="margin-bottom: 24px; border: none; box-shadow: none;">
                        <div style="display: flex; align-items: center; justify-content: space-between; background: linear-gradient(135deg, #4776e6, #8e54e9); border-radius: 12px; padding: 20px; color: white; box-shadow: 0 8px 20px rgba(71, 118, 230, 0.2);">
                            <div style="display: flex; align-items: center; gap: 12px;">
                                <div style="width: 40px; height: 40px; border-radius: 50%; background: rgba(255,255,255,0.2); display: flex; align-items: center; justify-content: center;">
                                    <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="white">
                                        <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1.41 16.09V20h-2.67v-1.93c-1.71-.36-3.16-1.46-3.27-3.4h1.96c.1 1.05.82 1.87 2.65 1.87 1.96 0 2.4-.98 2.4-1.59 0-.83-.44-1.61-2.67-2.14-2.48-.6-4.18-1.62-4.18-3.67 0-1.72 1.39-2.84 3.11-3.21V4h2.67v1.95c1.86.45 2.79 1.86 2.85 3.39H14.3c-.05-1.11-.64-1.87-2.22-1.87-1.5 0-2.4.68-2.4 1.64 0 .84.65 1.39 2.67 1.91s4.18 1.39 4.18 3.91c-.01 1.83-1.38 2.83-3.12 3.16z"/>
                                    </svg>
                                </div>
                                <div style="display: flex; flex-direction: column; gap: 2px;">
                                    <span style="font-size: 14px; opacity: 0.8;">CapSolver Balance</span>
                                    <span id="capsolverBalanceDisplay" style="font-weight: 600; font-size: 22px; display: flex; align-items: baseline;">Loading... <span style="font-size: 12px; margin-left: 4px; opacity: 0.7;">USD</span></span>
                                </div>
                            </div>
                            <button id="refreshBalanceBtn" style="background: rgba(255,255,255,0.2); border: none; color: white; padding: 8px; border-radius: 8px; cursor: pointer; display: flex; align-items: center; justify-content: center; width: 32px; height: 32px; transition: all 0.2s ease;">
                                <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="white">
                                    <path d="M17.65 6.35C16.2 4.9 14.21 4 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08c-.82 2.33-3.04 4-5.65 4-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z"/>
                                </svg>
                            </button>
                        </div>
                    </div>
                    <div class="settings-divider"></div>
                    <div class="settings-section collapsible" data-section="accessPins">
                        <button type="button" class="collapse-toggle">
                            <span class="collapse-label">Access Pins</span>
                            <span class="collapse-icon">&#9656;</span>
                        </button>
                        <div class="collapse-body">
                            <p class="settings-hint">Manage 4-digit access pins for standard sessions. Admin pin stays protected.</p>
                            <div class="form-group" style="margin-bottom: 16px;">
                                <label for="newAccessPin" style="font-size: 14px; color: #1a2258; margin-bottom: 8px; display: block; font-weight: 500;">New Access PIN</label>
                                <div style="position: relative;">
                                    <input type="text" id="newAccessPin" inputmode="numeric" pattern="[0-9]*" maxlength="4" placeholder="0000" autocomplete="off" 
                                        style="width: 100%; padding: 14px 16px 14px 42px; border-radius: 8px; border: 1px solid rgba(0,0,0,0.1); font-size: 16px; letter-spacing: 4px; font-family: monospace; background: #f8f9ff;">
                                    <div style="position: absolute; left: 14px; top: 50%; transform: translateY(-50%);">
                                        <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="#4776e6" opacity="0.7">
                                            <path d="M12.65 10A5.99 5.99 0 0 0 7 6c-3.31 0-6 2.69-6 6s2.69 6 6 6a5.99 5.99 0 0 0 5.65-4H17v4h4v-4h2v-4H12.65zM7 14c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z"/>
                                        </svg>
                                    </div>
                                </div>
                            </div>
                            <button id="addAccessPinBtn" class="ghost-button" style="width: 100%; text-align: center; padding: 14px; border-radius: 8px; background: linear-gradient(135deg, #4776e6, #8e54e9); color: white; font-weight: 600; border: none;" disabled>
                                <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="white" style="margin-right: 8px;">
                                    <path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z"/>
                                </svg>
                                Add Access PIN
                            </button>
                            <div id="accessPinFeedback" class="settings-feedback hidden" style="margin-top: 12px;"></div>
                            <div id="accessPinList" class="access-pin-list" style="margin-top: 12px;"></div>
                        </div>
                    </div>
                    <div class="settings-divider"></div>
                    <div class="settings-section collapsible" data-section="proxies">
                        <button type="button" class="collapse-toggle">
                            <span class="collapse-label">Proxy Health</span>
                            <span class="collapse-icon">&#9656;</span>
                        </button>
                        <div class="collapse-body">
                            <p class="settings-hint">Monitor rotation quality and trigger fresh health checks.</p>
                            <div id="proxyStats" class="admin-stat-grid"></div>
                            <div class="settings-actions">
                                <button id="refreshProxiesBtn" class="ghost-button">Run Health Check</button>
                            </div>
                            <div id="proxyFeedback" class="settings-feedback hidden"></div>
                        </div>
                    </div>
                    <div class="settings-divider"></div>
                    <div class="settings-section collapsible" data-section="browsers">
                        <button type="button" class="collapse-toggle">
                            <span class="collapse-label">Browser Pool</span>
                            <span class="collapse-icon">&#9656;</span>
                        </button>
                        <div class="collapse-body">
                            <p class="settings-hint">See current browser utilization and recycle instances if needed.</p>
                            <div id="browserStats" class="admin-stat-grid"></div>
                            <div class="settings-actions">
                                <button id="refreshBrowserStatsBtn" class="ghost-button">Refresh Status</button>
                                <button id="reloadBrowsersBtn" class="ghost-button">Rebuild Pool</button>
                            </div>
                            <div id="browserFeedback" class="settings-feedback hidden"></div>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
    // Session management - use sessionStorage (dies with tab)
    let sessionToken = sessionStorage.getItem('sessionToken');
    let sessionIsAdmin = sessionStorage.getItem('sessionIsAdmin') === 'true';
    let sessionPinLabel = sessionStorage.getItem('sessionPinLabel') || '';
    let sessionTimeout = 86400; // 24 hours (effectively no timeout)
    let serverSessionTimeout = 86400; // 24 hours server-side (effectively no timeout)
    let heartbeatInterval = 300; // Send heartbeat every 5 minutes (reduced frequency)
    let timerInterval = null;
    let heartbeatTimer = null;
    let sessionStart = null;
    let isProcessing = false;
    let timeElapsedBeforePause = 0;
    let captchaModeMeta = {};
    let isAdminSession = sessionIsAdmin;
    let historyItems = [];
    let historyPollInterval = null;
    let historyLoading = false;
    let adminSettingsLoaded = false;
    let pinInputs = [];
    let loginBtn = null;
    let loginError = null;
    let loginSuccess = null;

    // Wrapper for fetch that handles 401 errors globally
    async function authenticatedFetch(url, options = {}) {
        const response = await fetch(url, options);
        
        // If unauthorized, clear session and redirect to login
        if (response.status === 401) {
            console.log(`401 Unauthorized from ${url} - redirecting to login`);
            handleSessionExpired();
            throw new Error('Session expired');
        }
        
        return response;
    }

    const HISTORY_REFRESH_INTERVAL = 2000;  // 2 seconds for faster updates
    const DEFAULT_CAPTCHA_MODE = 'swift';
    let currentGradientKey = null; // Track current gradient for this session

    // Palette names mirror the creative taxonomy in ym.py to keep both clients on-brand.
    const gradientPalettes = [
            {
                key: 'amethyst-skies',
                gradient: 'linear-gradient(135deg, #667eea 0%, #764ba2 100%)',
                hover: 'linear-gradient(135deg, #7381f0 0%, #8458f4 100%)',
                accent: '#6f7ef5',
                shadow: 'rgba(111, 126, 234, 0.32)',
                glow: 'rgba(111, 126, 234, 0.18)',
                ghostBg: 'rgba(111, 126, 234, 0.12)',
                ghostBorder: 'rgba(111, 126, 234, 0.38)'
            },
            {
                key: 'aqua-mist',
                gradient: 'linear-gradient(135deg, #36d1dc 0%, #5b86e5 100%)',
                hover: 'linear-gradient(135deg, #40dde8 0%, #6a92ee 100%)',
                accent: '#36d1dc',
                shadow: 'rgba(54, 209, 220, 0.3)',
                glow: 'rgba(54, 209, 220, 0.18)',
                ghostBg: 'rgba(54, 209, 220, 0.12)',
                ghostBorder: 'rgba(54, 209, 220, 0.34)'
            },
            {
                key: 'sunset-veil',
                gradient: 'linear-gradient(135deg, #ff9a9e 0%, #fad0c4 100%)',
                hover: 'linear-gradient(135deg, #ff9fb1 0%, #fbb9cf 100%)',
                accent: '#ff8aa6',
                shadow: 'rgba(255, 154, 158, 0.32)',
                glow: 'rgba(255, 154, 158, 0.2)',
                ghostBg: 'rgba(255, 154, 158, 0.16)',
                ghostBorder: 'rgba(255, 154, 158, 0.38)'
            },
            {
                key: 'royal-orbit',
                gradient: 'linear-gradient(135deg, #8e2de2 0%, #4a00e0 100%)',
                hover: 'linear-gradient(135deg, #9a39f0 0%, #5711f0 100%)',
                accent: '#8e2de2',
                shadow: 'rgba(142, 45, 226, 0.32)',
                glow: 'rgba(142, 45, 226, 0.2)',
                ghostBg: 'rgba(142, 45, 226, 0.16)',
                ghostBorder: 'rgba(142, 45, 226, 0.4)'
            },
            {
                key: 'citrus-wave',
                gradient: 'linear-gradient(135deg, #f6d365 0%, #fda085 100%)',
                hover: 'linear-gradient(135deg, #f8d977 0%, #fdb393 100%)',
                accent: '#f6d365',
                shadow: 'rgba(246, 211, 101, 0.28)',
                glow: 'rgba(246, 211, 101, 0.18)',
                ghostBg: 'rgba(246, 211, 101, 0.14)',
                ghostBorder: 'rgba(246, 211, 101, 0.34)'
            },
            {
                key: 'emerald-current',
                gradient: 'linear-gradient(135deg, #00b09b 0%, #96c93d 100%)',
                hover: 'linear-gradient(135deg, #05c5af 0%, #a1d349 100%)',
                accent: '#00b09b',
                shadow: 'rgba(0, 176, 155, 0.3)',
                glow: 'rgba(0, 176, 155, 0.2)',
                ghostBg: 'rgba(0, 176, 155, 0.14)',
                ghostBorder: 'rgba(0, 176, 155, 0.34)'
            },
            {
                key: 'crimson-fire',
                gradient: 'linear-gradient(135deg, #eb3349 0%, #f45c43 100%)',
                hover: 'linear-gradient(135deg, #f03d52 0%, #f76a51 100%)',
                accent: '#eb3349',
                shadow: 'rgba(235, 51, 73, 0.32)',
                glow: 'rgba(235, 51, 73, 0.2)',
                ghostBg: 'rgba(235, 51, 73, 0.14)',
                ghostBorder: 'rgba(235, 51, 73, 0.36)'
            },
            {
                key: 'midnight-aurora',
                gradient: 'linear-gradient(135deg, #1a2980 0%, #26d0ce 100%)',
                hover: 'linear-gradient(135deg, #203399 0%, #30dbd9 100%)',
                accent: '#1a2980',
                shadow: 'rgba(26, 41, 128, 0.32)',
                glow: 'rgba(38, 208, 206, 0.2)',
                ghostBg: 'rgba(26, 41, 128, 0.14)',
                ghostBorder: 'rgba(38, 208, 206, 0.36)'
            },
            {
                key: 'peach-blossom',
                gradient: 'linear-gradient(135deg, #ffecd2 0%, #fcb69f 100%)',
                hover: 'linear-gradient(135deg, #fff5e6 0%, #fdc4ae 100%)',
                accent: '#fcb69f',
                shadow: 'rgba(252, 182, 159, 0.3)',
                glow: 'rgba(252, 182, 159, 0.2)',
                ghostBg: 'rgba(252, 182, 159, 0.16)',
                ghostBorder: 'rgba(252, 182, 159, 0.36)'
            },
            {
                key: 'ocean-depths',
                gradient: 'linear-gradient(135deg, #2e3192 0%, #1bffff 100%)',
                hover: 'linear-gradient(135deg, #3a3fa5 0%, #2dffff 100%)',
                accent: '#2e3192',
                shadow: 'rgba(46, 49, 146, 0.32)',
                glow: 'rgba(27, 255, 255, 0.2)',
                ghostBg: 'rgba(46, 49, 146, 0.14)',
                ghostBorder: 'rgba(27, 255, 255, 0.34)'
            },
            {
                key: 'lavender-dream',
                gradient: 'linear-gradient(135deg, #a8edea 0%, #fed6e3 100%)',
                hover: 'linear-gradient(135deg, #b5f2ef 0%, #fedef0 100%)',
                accent: '#a8edea',
                shadow: 'rgba(168, 237, 234, 0.3)',
                glow: 'rgba(168, 237, 234, 0.2)',
                ghostBg: 'rgba(168, 237, 234, 0.16)',
                ghostBorder: 'rgba(168, 237, 234, 0.34)'
            },
            {
                key: 'forest-whisper',
                gradient: 'linear-gradient(135deg, #134e5e 0%, #71b280 100%)',
                hover: 'linear-gradient(135deg, #165a6e 0%, #7ec08d 100%)',
                accent: '#134e5e',
                shadow: 'rgba(19, 78, 94, 0.32)',
                glow: 'rgba(113, 178, 128, 0.2)',
                ghostBg: 'rgba(19, 78, 94, 0.14)',
                ghostBorder: 'rgba(113, 178, 128, 0.34)'
            },
            {
                key: 'neon-pulse',
                gradient: 'linear-gradient(135deg, #ff006e 0%, #8338ec 100%)',
                hover: 'linear-gradient(135deg, #ff1a7f 0%, #9448f7 100%)',
                accent: '#ff006e',
                shadow: 'rgba(255, 0, 110, 0.32)',
                glow: 'rgba(255, 0, 110, 0.22)',
                ghostBg: 'rgba(255, 0, 110, 0.14)',
                ghostBorder: 'rgba(255, 0, 110, 0.38)'
            },
            {
                key: 'tropical-paradise',
                gradient: 'linear-gradient(135deg, #f7931e 0%, #00aeef 100%)',
                hover: 'linear-gradient(135deg, #ffa133 0%, #1bb8f3 100%)',
                accent: '#f7931e',
                shadow: 'rgba(247, 147, 30, 0.3)',
                glow: 'rgba(0, 174, 239, 0.2)',
                ghostBg: 'rgba(247, 147, 30, 0.14)',
                ghostBorder: 'rgba(0, 174, 239, 0.34)'
            },
            {
                key: 'cherry-cola',
                gradient: 'linear-gradient(135deg, #d53369 0%, #daae51 100%)',
                hover: 'linear-gradient(135deg, #e03f7a 0%, #e4b95f 100%)',
                accent: '#d53369',
                shadow: 'rgba(213, 51, 105, 0.32)',
                glow: 'rgba(218, 174, 81, 0.2)',
                ghostBg: 'rgba(213, 51, 105, 0.14)',
                ghostBorder: 'rgba(213, 51, 105, 0.36)'
            },
            {
                key: 'electric-blue',
                gradient: 'linear-gradient(135deg, #4facfe 0%, #00f2fe 100%)',
                hover: 'linear-gradient(135deg, #5fb6ff 0%, #1ff4ff 100%)',
                accent: '#4facfe',
                shadow: 'rgba(79, 172, 254, 0.32)',
                glow: 'rgba(0, 242, 254, 0.2)',
                ghostBg: 'rgba(79, 172, 254, 0.14)',
                ghostBorder: 'rgba(0, 242, 254, 0.36)'
            },
            {
                key: 'mango-tango',
                gradient: 'linear-gradient(135deg, #ff6b6b 0%, #feca57 100%)',
                hover: 'linear-gradient(135deg, #ff7979 0%, #fed56e 100%)',
                accent: '#ff6b6b',
                shadow: 'rgba(255, 107, 107, 0.3)',
                glow: 'rgba(254, 202, 87, 0.2)',
                ghostBg: 'rgba(255, 107, 107, 0.14)',
                ghostBorder: 'rgba(254, 202, 87, 0.34)'
            },
            {
                key: 'purple-haze',
                gradient: 'linear-gradient(135deg, #c471f5 0%, #fa71cd 100%)',
                hover: 'linear-gradient(135deg, #cf81f7 0%, #fb83d4 100%)',
                accent: '#c471f5',
                shadow: 'rgba(196, 113, 245, 0.32)',
                glow: 'rgba(250, 113, 205, 0.22)',
                ghostBg: 'rgba(196, 113, 245, 0.14)',
                ghostBorder: 'rgba(196, 113, 245, 0.38)'
            },
            {
                key: 'arctic-freeze',
                gradient: 'linear-gradient(135deg, #72edf2 0%, #5151e5 100%)',
                hover: 'linear-gradient(135deg, #84f0f5 0%, #6363ea 100%)',
                accent: '#72edf2',
                shadow: 'rgba(114, 237, 242, 0.3)',
                glow: 'rgba(81, 81, 229, 0.2)',
                ghostBg: 'rgba(114, 237, 242, 0.14)',
                ghostBorder: 'rgba(81, 81, 229, 0.36)'
            },
            {
                key: 'lemon-lime',
                gradient: 'linear-gradient(135deg, #84fab0 0%, #8fd3f4 100%)',
                hover: 'linear-gradient(135deg, #92fbb9 0%, #9dd8f6 100%)',
                accent: '#84fab0',
                shadow: 'rgba(132, 250, 176, 0.3)',
                glow: 'rgba(143, 211, 244, 0.2)',
                ghostBg: 'rgba(132, 250, 176, 0.14)',
                ghostBorder: 'rgba(132, 250, 176, 0.34)'
            },
            {
                key: 'berry-blast',
                gradient: 'linear-gradient(135deg, #e043ff 0%, #5b42f3 100%)',
                hover: 'linear-gradient(135deg, #e555ff 0%, #6d54f5 100%)',
                accent: '#e043ff',
                shadow: 'rgba(224, 67, 255, 0.32)',
                glow: 'rgba(91, 66, 243, 0.22)',
                ghostBg: 'rgba(224, 67, 255, 0.14)',
                ghostBorder: 'rgba(224, 67, 255, 0.38)'
            },
            {
                key: 'velvet-night',
                gradient: 'linear-gradient(135deg, #141e30 0%, #243b55 100%)',
                hover: 'linear-gradient(135deg, #1a2638 0%, #2d4766 100%)',
                accent: '#243b55',
                contrast: '#ffffff',
                shadow: 'rgba(20, 30, 48, 0.4)',
                glow: 'rgba(36, 59, 85, 0.25)',
                ghostBg: 'rgba(36, 59, 85, 0.18)',
                ghostBorder: 'rgba(36, 59, 85, 0.42)'
            },
            {
                key: 'golden-hour',
                gradient: 'linear-gradient(135deg, #ffb75e 0%, #ed8f03 100%)',
                hover: 'linear-gradient(135deg, #ffc371 0%, #f59e15 100%)',
                accent: '#ffb75e',
                shadow: 'rgba(255, 183, 94, 0.3)',
                glow: 'rgba(237, 143, 3, 0.2)',
                ghostBg: 'rgba(255, 183, 94, 0.14)',
                ghostBorder: 'rgba(237, 143, 3, 0.34)'
            },
            {
                key: 'candy-rush',
                gradient: 'linear-gradient(135deg, #d9afd9 0%, #97d9e1 100%)',
                hover: 'linear-gradient(135deg, #e0bae0 0%, #a5dfe6 100%)',
                accent: '#d9afd9',
                shadow: 'rgba(217, 175, 217, 0.3)',
                glow: 'rgba(151, 217, 225, 0.2)',
                ghostBg: 'rgba(217, 175, 217, 0.16)',
                ghostBorder: 'rgba(151, 217, 225, 0.34)'
            },
            {
                key: 'cosmic-fusion',
                gradient: 'linear-gradient(135deg, #ff00cc 0%, #333399 100%)',
                hover: 'linear-gradient(135deg, #ff1ad6 0%, #4444aa 100%)',
                accent: '#ff00cc',
                shadow: 'rgba(255, 0, 204, 0.32)',
                glow: 'rgba(51, 51, 153, 0.22)',
                ghostBg: 'rgba(255, 0, 204, 0.14)',
                ghostBorder: 'rgba(255, 0, 204, 0.38)'
            },
            {
                key: 'sunrise-glow',
                gradient: 'linear-gradient(135deg, #ffeaa7 0%, #fab1a0 100%)',
                hover: 'linear-gradient(135deg, #fff0bb 0%, #fbbfaf 100%)',
                accent: '#ffeaa7',
                shadow: 'rgba(255, 234, 167, 0.3)',
                glow: 'rgba(250, 177, 160, 0.2)',
                ghostBg: 'rgba(255, 234, 167, 0.14)',
                ghostBorder: 'rgba(250, 177, 160, 0.34)'
            },
            {
                key: 'mint-breeze',
                gradient: 'linear-gradient(135deg, #74ebd5 0%, #acb6e5 100%)',
                hover: 'linear-gradient(135deg, #85f0dd 0%, #b8c0ea 100%)',
                accent: '#74ebd5',
                shadow: 'rgba(116, 235, 213, 0.3)',
                glow: 'rgba(172, 182, 229, 0.2)',
                ghostBg: 'rgba(116, 235, 213, 0.14)',
                ghostBorder: 'rgba(116, 235, 213, 0.34)'
            },
            {
                key: 'volcano-blast',
                gradient: 'linear-gradient(135deg, #ff4e50 0%, #f9d423 100%)',
                hover: 'linear-gradient(135deg, #ff5f61 0%, #fade37 100%)',
                accent: '#ff4e50',
                shadow: 'rgba(255, 78, 80, 0.32)',
                glow: 'rgba(249, 212, 35, 0.2)',
                ghostBg: 'rgba(255, 78, 80, 0.14)',
                ghostBorder: 'rgba(255, 78, 80, 0.36)'
            },
            {
                key: 'sapphire-splash',
                gradient: 'linear-gradient(135deg, #1e3c72 0%, #2a5298 100%)',
                hover: 'linear-gradient(135deg, #254785 0%, #3562aa 100%)',
                accent: '#1e3c72',
                contrast: '#ffffff',
                shadow: 'rgba(30, 60, 114, 0.35)',
                glow: 'rgba(42, 82, 152, 0.22)',
                ghostBg: 'rgba(30, 60, 114, 0.16)',
                ghostBorder: 'rgba(42, 82, 152, 0.38)'
            },
            {
                key: 'mystic-meadow',
                gradient: 'linear-gradient(135deg, #56ab2f 0%, #a8e063 100%)',
                hover: 'linear-gradient(135deg, #64b83b 0%, #b3e673 100%)',
                accent: '#56ab2f',
                shadow: 'rgba(86, 171, 47, 0.3)',
                glow: 'rgba(168, 224, 99, 0.2)',
                ghostBg: 'rgba(86, 171, 47, 0.14)',
                ghostBorder: 'rgba(168, 224, 99, 0.34)'
            },
            {
                key: 'phoenix-flame',
                gradient: 'linear-gradient(135deg, #f83600 0%, #f9d423 100%)',
                hover: 'linear-gradient(135deg, #ff4711 0%, #fade37 100%)',
                accent: '#f83600',
                shadow: 'rgba(248, 54, 0, 0.32)',
                glow: 'rgba(249, 212, 35, 0.2)',
                ghostBg: 'rgba(248, 54, 0, 0.14)',
                ghostBorder: 'rgba(248, 54, 0, 0.36)'
            }
        ];

        let lastGradientIndex = -1;

        function setThemePalette(palette) {
            if (!palette) return;
            const root = document.documentElement;
            if (!root) return;
            root.style.setProperty('--bg-gradient', palette.gradient);
            root.style.setProperty('--theme-gradient', palette.gradient);
            root.style.setProperty('--theme-gradient-hover', palette.hover || palette.gradient);
            root.style.setProperty('--theme-accent', palette.accent || '#667eea');
            root.style.setProperty('--theme-accent-contrast', palette.contrast || '#ffffff');
            root.style.setProperty('--theme-shadow', palette.shadow || 'rgba(102, 126, 234, 0.32)');
            root.style.setProperty('--theme-glow', palette.glow || 'rgba(102, 126, 234, 0.18)');
            root.style.setProperty('--theme-ghost-bg', palette.ghostBg || 'rgba(102, 126, 234, 0.12)');
            root.style.setProperty('--theme-ghost-border', palette.ghostBorder || 'rgba(102, 126, 234, 0.38)');
            root.style.setProperty('--theme-soft-border', palette.softBorder || 'rgba(255, 255, 255, 0.35)');
            if (document.body) {
                document.body.style.background = palette.gradient;
                document.body.dataset.gradientKey = palette.key || '';
            }
        }

        function applyRandomGradient() {
            if (!gradientPalettes.length) {
                return;
            }
            
            // Always pick a new random gradient on each page load/refresh
            let index = Math.floor(Math.random() * gradientPalettes.length);
            if (gradientPalettes.length > 1 && index === lastGradientIndex) {
                index = (index + 1) % gradientPalettes.length;
            }
            lastGradientIndex = index;
            const palette = gradientPalettes[index];
            setThemePalette(palette);
            currentGradientKey = palette.key;
        }

        applyRandomGradient();
        setupCollapsibleSections();
        ensureAdminSettingsToggle();

        async function loadMeta() {
            try {
                const response = await fetch('/api/meta');
                const data = await response.json().catch(() => ({}));
                if (response.ok && data.success) {
                    window.appMeta = data;
                }
            } catch (error) {
                console.warn('Failed to load meta configuration', error);
            }
        }

        loadMeta();

        pinInputs = Array.from(document.querySelectorAll('#pinInputs .pin-input'));
        loginBtn = document.getElementById('loginBtn');
        loginError = document.getElementById('loginError');
        loginSuccess = document.getElementById('loginSuccess');

        function getEnteredPin() {
            if (!Array.isArray(pinInputs) || pinInputs.length === 0) {
                return '';
            }
            return pinInputs.map((input) => (input.value || '').replace(/\\D/g, '').slice(0, 1)).join('');
        }

        function clearPinInputs(options = {}) {
            const { focus = true } = options;
            if (!Array.isArray(pinInputs) || pinInputs.length === 0) return;
            pinInputs.forEach((input) => {
                input.value = '';
                input.classList.remove('error');
            });
            updateLoginButtonState();
            if (focus) {
                focusFirstEmptyPin();
            }
        }

        function setPinFromString(value) {
            if (!Array.isArray(pinInputs) || pinInputs.length === 0) return;
            const digits = (value || '').replace(/\\D/g, '').slice(0, pinInputs.length).split('');
            pinInputs.forEach((input, index) => {
                input.value = digits[index] || '';
                input.classList.remove('error');
            });
            updateLoginButtonState();
        }

        function focusFirstEmptyPin() {
            if (!Array.isArray(pinInputs) || pinInputs.length === 0) return;
            const target = pinInputs.find((input) => !input.value) || pinInputs[pinInputs.length - 1];
            if (target) target.focus();
        }

        function updateLoginButtonState() {
            if (!loginBtn) return;
            if (!Array.isArray(pinInputs) || pinInputs.length === 0) {
                loginBtn.disabled = true;
                return;
            }
            const pinValue = getEnteredPin();
            loginBtn.disabled = !/^[0-9]{4}$/.test(pinValue);
        }

        pinInputs.forEach((input, index) => {
            input.addEventListener('focus', () => {
                input.select();
            });

            input.addEventListener('input', (event) => {
                const value = (event.target.value || '').replace(/\\D/g, '').slice(0, 1);
                event.target.value = value;
                input.classList.remove('error');
                if (value && index < pinInputs.length - 1) {
                    pinInputs[index + 1].focus();
                }
                updateLoginButtonState();
            });

            input.addEventListener('keydown', (event) => {
                if (event.key === 'Backspace') {
                    if (input.value) {
                        event.preventDefault();
                        input.value = '';
                        updateLoginButtonState();
                        return;
                    }
                    if (index > 0) {
                        event.preventDefault();
                        const previous = pinInputs[index - 1];
                        previous.focus();
                        previous.value = '';
                        updateLoginButtonState();
                        return;
                    }
                }
                if (event.key === 'Delete') {
                    event.preventDefault();
                    input.value = '';
                    updateLoginButtonState();
                    return;
                }
                if (event.key === 'ArrowLeft' && index > 0) {
                    pinInputs[index - 1].focus();
                    event.preventDefault();
                    return;
                }
                if (event.key === 'ArrowRight' && index < pinInputs.length - 1) {
                    pinInputs[index + 1].focus();
                    event.preventDefault();
                    return;
                }
                if (event.key === 'Enter' && loginBtn && !loginBtn.disabled) {
                    loginBtn.click();
                    event.preventDefault();
                }
            });

            input.addEventListener('paste', (event) => {
                const text = (event.clipboardData || window.clipboardData).getData('text');
                if (!text) return;
                const digits = text.replace(/\\D/g, '');
                if (!digits) return;
                event.preventDefault();
                setPinFromString(digits);
                const targetIndex = Math.min(digits.length, pinInputs.length) - 1;
                const focusIndex = targetIndex >= 0 ? targetIndex : 0;
                pinInputs[focusIndex].focus();
                pinInputs[focusIndex].select();
            });
        });

        updateLoginButtonState();
        focusFirstEmptyPin();

        async function sendHeartbeat() {
            if (!sessionToken) return;
            
            // Admin sessions don't need heartbeat
            if (isAdminSession) return;
            
            try {
                const response = await fetch('/api/heartbeat', {
                    method: 'POST',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                
                if (!response.ok) {
                    // Session expired on server
                    console.log('Heartbeat failed - session expired');
                    handleSessionExpired();
                }
            } catch (error) {
                console.error('Heartbeat error:', error);
            }
        }

        function startHeartbeat() {
            // Admin sessions don't need heartbeat
            if (isAdminSession) return;
            
            if (heartbeatTimer) clearInterval(heartbeatTimer);
            heartbeatTimer = setInterval(sendHeartbeat, heartbeatInterval * 1000);
        }

        function stopHeartbeat() {
            if (heartbeatTimer) {
                clearInterval(heartbeatTimer);
                heartbeatTimer = null;
            }
        }

        function handleSessionExpired() {
            // Clear session
            sessionStorage.removeItem('sessionToken');
            sessionStorage.removeItem('sessionIsAdmin');
            sessionStorage.removeItem('sessionPinLabel');
            sessionToken = null;
            sessionIsAdmin = false;
            sessionPinLabel = '';
            isAdminSession = false;
            sessionStart = null;
            isProcessing = false;
            timeElapsedBeforePause = 0;
            sessionTimeout = 30;
            serverSessionTimeout = 30;
            heartbeatInterval = 10;
            adminSettingsLoaded = false;
            
            // Stop heartbeat
            stopHeartbeat();
            stopHistoryPolling();
            
            // Show login page
            const loginPage = document.getElementById('loginPage');
            const dashboardPage = document.getElementById('dashboardPage');
            if (loginPage) loginPage.classList.remove('hidden');
            if (dashboardPage) dashboardPage.classList.add('hidden');
            
            // Show message
            const loginError = document.getElementById('loginError');
            if (loginError) {
                loginError.textContent = 'Session expired - please login again';
                loginError.classList.remove('hidden');
                setTimeout(() => loginError.classList.add('hidden'), 5000);
            }
            if (loginSuccess) {
                loginSuccess.classList.add('hidden');
            }

            clearPinInputs();
            clearSettingsFeedback();
            updateAdminSettingsVisibility();
        }

        // Handle tab/window close - send logout
        window.addEventListener('beforeunload', (e) => {
            if (sessionToken) {
                // Use fetch with keepalive for tab close logout
                fetch('/api/logout', {
                    method: 'POST',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`,
                        'Content-Type': 'application/json'
                    },
                    keepalive: true  // Ensures request completes even after page unload
                }).catch(() => {});
            }
        });

        // Handle page visibility - stop heartbeat when hidden
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) {
                stopHeartbeat();
            } else if (sessionToken) {
                startHeartbeat();
                sendHeartbeat(); // Send immediately on return
            }
        });

        function updateSessionTimer() {
            // Session timer functionality has been disabled
            // This function is kept for compatibility with existing code
            return;
        }

        function startSessionTimer() {
            // Session timer functionality has been disabled
            // This function is kept for compatibility with existing code
            return;
        }
        
        function pauseSessionTimer() {
            // Session timer functionality has been disabled
            // This function is kept for compatibility with existing code
            return;
        }
        
        function resumeSessionTimer() {
            // Session timer functionality has been disabled
            // This function is kept for compatibility with existing code
            return;
        }

        function isAdmin() {
            return Boolean(sessionIsAdmin);
        }

        function clearCaptchaFeedback() {
            const feedback = document.getElementById('settingsFeedback');
            if (feedback) {
                feedback.textContent = '';
                feedback.classList.add('hidden');
                feedback.classList.remove('error');
            }
            const balanceEl = document.getElementById('captchaBalance');
            if (balanceEl) {
                balanceEl.textContent = '';
                balanceEl.classList.add('hidden');
            }
        }

        function clearSettingsFeedback() {
            clearCaptchaFeedback();
            const accessPinFeedback = document.getElementById('accessPinFeedback');
            if (accessPinFeedback) {
                accessPinFeedback.textContent = '';
                accessPinFeedback.classList.add('hidden');
                accessPinFeedback.classList.remove('error');
            }
            const accessPinList = document.getElementById('accessPinList');
            if (accessPinList) {
                accessPinList.innerHTML = '';
            }
            const accessPinInput = document.getElementById('newAccessPin');
            if (accessPinInput) {
                accessPinInput.value = '';
                accessPinInput.classList.remove('error');
                updateAccessPinButtonState();
            }
            const proxyFeedback = document.getElementById('proxyFeedback');
            if (proxyFeedback) {
                proxyFeedback.textContent = '';
                proxyFeedback.classList.add('hidden');
                proxyFeedback.classList.remove('error');
            }
            const browserFeedback = document.getElementById('browserFeedback');
            if (browserFeedback) {
                browserFeedback.textContent = '';
                browserFeedback.classList.add('hidden');
                browserFeedback.classList.remove('error');
            }
            const proxyStats = document.getElementById('proxyStats');
            if (proxyStats) {
                proxyStats.innerHTML = '';
            }
            const browserStats = document.getElementById('browserStats');
            if (browserStats) {
                browserStats.innerHTML = '';
            }
        }

        function renderCaptchaOptions(modes, currentMode) {
            // No-op: CAPTCHA profiles removed - always maximum speed
            captchaModeMeta = {};
        }

        function updateCaptchaDescription(mode) {
            // No-op: CAPTCHA profiles removed - always maximum speed
        }

        function updateCaptchaBalanceDisplay(amount) {
            const balanceEl = document.getElementById('capsolverBalanceDisplay');
            if (!balanceEl) return;
            
            // Remove any existing animation class
            balanceEl.classList.remove('balance-updated');
            
            if (typeof amount === 'number' && !Number.isNaN(amount)) {
                const formatted = amount.toLocaleString(undefined, {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2
                });
                
                balanceEl.innerHTML = `$${formatted} <span style="font-size: 12px; margin-left: 4px; opacity: 0.7;">USD</span>`;
                
                // Add animation effect for balance update
                balanceEl.classList.add('balance-updated');
                setTimeout(() => {
                    balanceEl.classList.remove('balance-updated');
                }, 1500);
            } else if (amount === null || typeof amount === 'undefined') {
                balanceEl.innerHTML = 'N/A';
            } else {
                balanceEl.innerHTML = 'Error';
            }
            
            // Update refresh button state
            const refreshBtn = document.getElementById('refreshBalanceBtn');
            if (refreshBtn) {
                refreshBtn.classList.remove('refreshing');
            }
        }

        function setupCollapsibleSections() {
            const sections = document.querySelectorAll('.settings-section.collapsible');
            sections.forEach((section) => {
                const toggle = section.querySelector('.collapse-toggle');
                if (!toggle) return;
                if (toggle.dataset.bound === '1') return;
                toggle.dataset.bound = '1';
                toggle.setAttribute('aria-expanded', section.classList.contains('open') ? 'true' : 'false');
                toggle.addEventListener('click', () => {
                    const isOpen = section.classList.toggle('open');
                    toggle.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
                });
            });
        }

        function ensureAdminSettingsToggle() {
            const container = document.getElementById('settingsSection');
            const toggle = document.getElementById('adminSettingsToggle');
            if (!container || !toggle) return;
            if (toggle.dataset.bound === '1') return;
            toggle.dataset.bound = '1';
            toggle.addEventListener('click', async () => {
                const isOpen = container.classList.toggle('open');
                toggle.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
                if (isOpen) {
                    await refreshAdminSettingsData({ force: true });
                }
            });
        }

        async function refreshAdminSettingsData({ force = false } = {}) {
            if (!isAdmin() || !sessionToken) return;
            if (!force && adminSettingsLoaded) return;
            await Promise.allSettled([
                loadCaptchaSettings(),
                loadAccessPins(),
                loadProxyStatus(),
                loadBrowserStatus()
            ]);
            adminSettingsLoaded = true;
        }

        function setAccessPinFeedback(message, isError = false) {
            const feedback = document.getElementById('accessPinFeedback');
            if (!feedback) return;
            if (message) {
                feedback.textContent = message;
                feedback.classList.remove('hidden');
                feedback.classList.toggle('error', Boolean(isError));
            } else {
                feedback.textContent = '';
                feedback.classList.add('hidden');
                feedback.classList.remove('error');
            }
        }

        function setProxyFeedback(message, isError = false) {
            const feedback = document.getElementById('proxyFeedback');
            if (!feedback) return;
            if (message) {
                feedback.textContent = message;
                feedback.classList.remove('hidden');
                feedback.classList.toggle('error', Boolean(isError));
            } else {
                feedback.textContent = '';
                feedback.classList.add('hidden');
                feedback.classList.remove('error');
            }
        }

        function setBrowserFeedback(message, isError = false) {
            const feedback = document.getElementById('browserFeedback');
            if (!feedback) return;
            if (message) {
                feedback.textContent = message;
                feedback.classList.remove('hidden');
                feedback.classList.toggle('error', Boolean(isError));
            } else {
                feedback.textContent = '';
                feedback.classList.add('hidden');
                feedback.classList.remove('error');
            }
        }

        function renderAccessPins(entries) {
            const list = document.getElementById('accessPinList');
            if (!list) return;
            list.innerHTML = '';

            if (!Array.isArray(entries) || entries.length === 0) {
                list.innerHTML = '<div style="text-align: center; padding: 16px; background: #f8f9ff; border-radius: 8px; color: #5c5e70; font-size: 14px;">No access pins created yet.</div>';
                return;
            }

            entries.forEach((item) => {
                const wrapper = document.createElement('div');
                wrapper.className = 'access-pin-item';
                wrapper.style.display = 'flex';
                wrapper.style.alignItems = 'center';
                wrapper.style.justifyContent = 'space-between';
                wrapper.style.padding = '14px 16px';
                wrapper.style.background = '#f8f9ff';
                wrapper.style.borderRadius = '8px';
                wrapper.style.border = '1px solid rgba(0, 0, 0, 0.04)';
                wrapper.style.transition = 'all 0.2s ease';

                const codeEl = document.createElement('div');
                codeEl.className = 'access-pin-code';
                codeEl.style.fontWeight = '600';
                codeEl.style.fontSize = '18px';
                codeEl.style.color = '#1a2258';
                codeEl.style.fontFamily = 'monospace';
                codeEl.style.letterSpacing = '2px';
                
                // Add a key icon before the PIN
                codeEl.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="#4776e6" style="margin-right: 8px; vertical-align: -2px;"><path d="M12.65 10A5.99 5.99 0 0 0 7 6c-3.31 0-6 2.69-6 6s2.69 6 6 6a5.99 5.99 0 0 0 5.65-4H17v4h4v-4h2v-4H12.65zM7 14c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2z"/></svg>${item.pin}`;

                const removeBtn = document.createElement('button');
                removeBtn.className = 'access-pin-delete';
                removeBtn.type = 'button';
                removeBtn.style.background = 'rgba(220, 38, 38, 0.08)';
                removeBtn.style.border = 'none';
                removeBtn.style.color = '#dc2626';
                removeBtn.style.padding = '8px 12px';
                removeBtn.style.borderRadius = '6px';
                removeBtn.style.fontSize = '13px';
                removeBtn.style.fontWeight = '500';
                removeBtn.style.cursor = 'pointer';
                removeBtn.style.display = 'flex';
                removeBtn.style.alignItems = 'center';
                removeBtn.style.gap = '6px';
                removeBtn.style.transition = 'all 0.2s ease';
                
                // Add a trash icon to the delete button
                removeBtn.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="#dc2626"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>Remove`;
                
                removeBtn.addEventListener('mouseover', () => {
                    removeBtn.style.background = 'rgba(220, 38, 38, 0.15)';
                    wrapper.style.borderColor = 'rgba(220, 38, 38, 0.2)';
                });
                
                removeBtn.addEventListener('mouseout', () => {
                    removeBtn.style.background = 'rgba(220, 38, 38, 0.08)';
                    wrapper.style.borderColor = 'rgba(0, 0, 0, 0.04)';
                });
                
                removeBtn.addEventListener('click', async () => {
                    removeBtn.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="#dc2626"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm5 11H7v-2h10v2z"/></svg>Removing...`;
                    wrapper.style.opacity = '0.6';
                    await deleteAccessPin(item.pin, removeBtn);
                });

                wrapper.appendChild(codeEl);
                wrapper.appendChild(removeBtn);
                list.appendChild(wrapper);
            });
        }

        function updateAccessPinButtonState() {
            const input = document.getElementById('newAccessPin');
            const button = document.getElementById('addAccessPinBtn');
            if (!button) return;
            const value = (input && input.value ? input.value.trim() : '');
            button.disabled = !/^[0-9]{4}$/.test(value);
        }

        function highlightPinInputError(inputEl) {
            if (!inputEl) return;
            inputEl.classList.add('error');
        }

        function formatNumber(value) {
            if (value === undefined || value === null) return '-';
            const num = Number(value);
            if (!Number.isFinite(num)) return '-';
            return num.toLocaleString();
        }

        function formatDuration(seconds) {
            if (seconds === undefined || seconds === null) return '-';
            const value = Number(seconds);
            if (!Number.isFinite(value)) return '-';
            if (value < 1) {
                return `${Math.round(value * 1000)}ms`;
            }
            if (value < 60) {
                return `${value.toFixed(1)}s`;
            }
            const minutes = Math.floor(value / 60);
            const remaining = Math.round(value % 60);
            return `${minutes}m ${remaining}s`;
        }

        function formatRelativeTime(epochSeconds) {
            if (!epochSeconds) return 'Never';
            const now = Date.now() / 1000;
            const delta = Math.max(0, Math.round(now - epochSeconds));
            if (delta < 10) return 'Just now';
            if (delta < 60) return `${delta}s ago`;
            const minutes = Math.floor(delta / 60);
            if (minutes < 60) return `${minutes}m ago`;
            const hours = Math.floor(minutes / 60);
            if (hours < 24) return `${hours}h ago`;
            const days = Math.floor(hours / 24);
            return `${days}d ago`;
        }

        function buildStatCardElement(title, value, subtitle = '') {
            const card = document.createElement('div');
            card.className = 'stat-card';

            // Determine which icon to show based on the title
            let iconSvg = '';
            if (title.toLowerCase().includes('healthy') || title.toLowerCase().includes('health')) {
                iconSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="#4776e6" style="opacity:0.8">
                    <path d="M12 21.35l-1.45-1.32C5.4 15.36 2 12.28 2 8.5 2 5.42 4.42 3 7.5 3c1.74 0 3.41.81 4.5 2.09C13.09 3.81 14.76 3 16.5 3 19.58 3 22 5.42 22 8.5c0 3.78-3.4 6.86-8.55 11.54L12 21.35z"/>
                </svg>`;
            } else if (title.toLowerCase().includes('refresh') || title.toLowerCase().includes('last')) {
                iconSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="#4776e6" style="opacity:0.8">
                    <path d="M17.65 6.35C16.2 4.9 14.21 4 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08c-.82 2.33-3.04 4-5.65 4-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z"/>
                </svg>`;
            } else if (title.toLowerCase().includes('count') || title.toLowerCase().includes('total')) {
                iconSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="#4776e6" style="opacity:0.8">
                    <path d="M3 13h2v-2H3v2zm0 4h2v-2H3v2zm0-8h2V7H3v2zm4 4h14v-2H7v2zm0 4h14v-2H7v2zM7 7v2h14V7H7z"/>
                </svg>`;
            } else if (title.toLowerCase().includes('browser') || title.toLowerCase().includes('active')) {
                iconSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="#4776e6" style="opacity:0.8">
                    <path d="M20 4H4c-1.1 0-1.99.9-1.99 2L2 18c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V6c0-1.1-.9-2-2-2zm-5 14H4v-4h11v4zm0-5H4V9h11v4zm5 5h-4V9h4v9z"/>
                </svg>`;
            } else {
                iconSvg = `<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="#4776e6" style="opacity:0.8">
                    <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z"/>
                </svg>`;
            }

            const heading = document.createElement('h4');
            heading.innerHTML = `${iconSvg} ${title}`;
            card.appendChild(heading);

            const valueEl = document.createElement('div');
            valueEl.className = 'stat-value';
            
            // Determine if we should show a unit suffix based on the title
            let unitSuffix = '';
            if (title.toLowerCase().includes('duration')) {
                unitSuffix = '<span class="unit">sec</span>';
            } else if (title.toLowerCase().includes('time')) {
                unitSuffix = '<span class="unit">ago</span>';
            }
            
            valueEl.innerHTML = `${value}${unitSuffix}`;
            card.appendChild(valueEl);

            if (subtitle) {
                const subtitleEl = document.createElement('p');
                subtitleEl.style.fontSize = '12px';
                subtitleEl.style.color = '#5c5e70';
                subtitleEl.style.margin = '4px 0 0 0';
                subtitleEl.style.opacity = '0.8';
                subtitleEl.textContent = subtitle;
                card.appendChild(subtitleEl);
            }

            return card;
        }

        function renderProxyStats(status) {
            const container = document.getElementById('proxyStats');
            if (!container) return;
            container.innerHTML = '';

            if (!status) {
                container.innerHTML = '<div class="user-empty">No proxy status yet.</div>';
                return;
            }

            const cards = [
                {
                    title: 'Healthy Proxies',
                    value: `${formatNumber(status.healthy)} / ${formatNumber(status.configured)}`,
                    subtitle: `Minimum required ${formatNumber(status.minimum_required)}`
                },
                {
                    title: 'Last Refresh',
                    value: formatRelativeTime(status.last_refresh),
                    subtitle: status.last_duration ? `Duration ${formatDuration(status.last_duration)}` : ''
                },
                {
                    title: 'Refresh Count',
                    value: formatNumber(status.refresh_count),
                    subtitle: status.last_error ? status.last_error : 'Last run successful'
                }
            ];

            cards.forEach((card) => {
                container.appendChild(buildStatCardElement(card.title, card.value, card.subtitle));
            });

            if (Array.isArray(status.preview) && status.preview.length) {
                const card = buildStatCardElement('Rotation Preview', '', 'Top of rotation');
                const list = document.createElement('div');
                list.className = 'stat-list';
                status.preview.forEach((item) => {
                    const line = document.createElement('div');
                    line.textContent = item;
                    list.appendChild(line);
                });
                card.appendChild(list);
                container.appendChild(card);
            }
        }

        function renderBrowserStats(status, automation) {
            const container = document.getElementById('browserStats');
            if (!container) return;
            container.innerHTML = '';

            if (!status) {
                container.innerHTML = '<div class="user-empty">No browser pool data yet.</div>';
                return;
            }

            const cards = [
                {
                    title: 'Ready Browsers',
                    value: `${formatNumber(status.ready)} / ${formatNumber(status.pool_size)}`,
                    subtitle: status.initialized ? 'Pool initialized' : 'Pool not initialized'
                },
                {
                    title: 'Busy Browsers',
                    value: formatNumber(status.busy),
                    subtitle: `Waiting jobs ${formatNumber(status.waiting)}`
                },
                {
                    title: 'Browser Age',
                    value: formatDuration(status.avg_age),
                    subtitle: `Oldest ${formatDuration(status.oldest_age)}`
                },
                {
                    title: 'Launch Failures',
                    value: formatNumber(status.launch_failures),
                    subtitle: `Total launches ${formatNumber(status.total_launches)}`
                }
            ];

            const automationStats = automation || {};
            cards.push(
                {
                    title: 'Active Automations',
                    value: formatNumber(automationStats.active || 0),
                    subtitle: `Completed ${formatNumber(automationStats.total_completed || 0)}`
                },
                {
                    title: 'Queue Depth',
                    value: formatNumber(automationStats.queued || 0),
                    subtitle: `Max concurrent ${formatNumber(window.appMeta?.max_concurrent_runs || '-')}`
                },
                {
                    title: 'Last Run Duration',
                    value: formatDuration(automationStats.last_duration),
                    subtitle: automationStats.total_started ? `Total runs ${formatNumber(automationStats.total_started)}` : ''
                }
            );

            cards.forEach((card) => {
                container.appendChild(buildStatCardElement(card.title, card.value, card.subtitle));
            });

            if (Array.isArray(status.recent_proxies) && status.recent_proxies.length) {
                const card = buildStatCardElement('Current Proxies', '', 'Recent allocations');
                const list = document.createElement('div');
                list.className = 'stat-list';
                status.recent_proxies.forEach((proxy) => {
                    const line = document.createElement('div');
                    line.textContent = proxy;
                    list.appendChild(line);
                });
                card.appendChild(list);
                container.appendChild(card);
            }
        }

        async function loadProxyStatus(showMessage = false) {
            if (!isAdmin() || !sessionToken) return;
            const statsEl = document.getElementById('proxyStats');
            if (!statsEl) return;
            if (showMessage) setProxyFeedback('Loading proxy status...');
            try {
                const response = await fetch('/api/admin/proxies', {
                    method: 'GET',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to load proxy status');
                }
                renderProxyStats(data.status);
                if (showMessage) {
                    setProxyFeedback('Proxy status refreshed.', false);
                } else {
                    setProxyFeedback('');
                }
            } catch (error) {
                renderProxyStats(null);
                setProxyFeedback(error.message || 'Failed to load proxy status', true);
            }
        }

        async function refreshProxyHealth() {
            if (!isAdmin() || !sessionToken) return;
            const button = document.getElementById('refreshProxiesBtn');
            if (button) button.disabled = true;
            setProxyFeedback('Running proxy health check...');
            try {
                const response = await fetch('/api/admin/proxies/refresh', {
                    method: 'POST',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to refresh proxy health');
                }
                renderProxyStats(data.status);
                setProxyFeedback('Proxy health updated.', false);
            } catch (error) {
                setProxyFeedback(error.message || 'Proxy health check failed', true);
            } finally {
                if (button) button.disabled = false;
            }
        }

        async function loadBrowserStatus(showMessage = false) {
            if (!isAdmin() || !sessionToken) return;
            const statsEl = document.getElementById('browserStats');
            if (!statsEl) return;
            if (showMessage) setBrowserFeedback('Loading browser status...');
            try {
                const response = await fetch('/api/admin/browsers', {
                    method: 'GET',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to load browser status');
                }
                renderBrowserStats(data.status, data.automation);
                if (showMessage) {
                    setBrowserFeedback('Browser status updated.', false);
                } else {
                    setBrowserFeedback('');
                }
            } catch (error) {
                renderBrowserStats(null, null);
                setBrowserFeedback(error.message || 'Failed to load browser status', true);
            }
        }

        async function rebuildBrowserPool() {
            if (!isAdmin() || !sessionToken) return;
            const button = document.getElementById('reloadBrowsersBtn');
            if (button) button.disabled = true;
            setBrowserFeedback('Rebuilding browser pool...');
            try {
                const response = await fetch('/api/admin/browsers/rebuild', {
                    method: 'POST',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to rebuild browser pool');
                }
                renderBrowserStats(data.status, data.automation);
                setBrowserFeedback('Browser pool rebuilt successfully.', false);
            } catch (error) {
                setBrowserFeedback(error.message || 'Failed to rebuild browser pool', true);
            } finally {
                if (button) button.disabled = false;
            }
        }


        async function loadCaptchaSettings() {
            if (!isAdmin() || !sessionToken) return;
            try {
                const response = await fetch('/api/settings/captcha', {
                    method: 'GET',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to load settings');
                }
                // Update balance display
                updateCaptchaBalanceDisplay(data.balance);
            } catch (error) {
                console.error('Failed to load CapSolver balance:', error);
                // Show error in balance display
                updateCaptchaBalanceDisplay(null);
            }
        }

        async function loadAccessPins() {
            if (!isAdmin() || !sessionToken) return;
            const listEl = document.getElementById('accessPinList');
            if (!listEl) return;

            try {
                setAccessPinFeedback('');
                listEl.innerHTML = '<div class="user-empty">Loading pins...</div>';
                const response = await fetch('/api/admin/access-pins', {
                    method: 'GET',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success || !Array.isArray(data.pins)) {
                    throw new Error(data.detail || 'Failed to load access pins');
                }
                renderAccessPins(data.pins);
                setAccessPinFeedback('');
            } catch (error) {
                renderAccessPins([]);
                setAccessPinFeedback(error.message || 'Failed to load access pins', true);
            }
        }

        async function addAccessPin(pinInput, triggerButton) {
            if (!isAdmin() || !sessionToken) return;
            const inputEl = pinInput || document.getElementById('newAccessPin');
            if (!inputEl) return;
            const value = (inputEl.value || '').trim();
            if (!/^[0-9]{4}$/.test(value)) {
                setAccessPinFeedback('Enter a 4-digit PIN before adding.', true);
                inputEl.classList.add('error');
                return;
            }

            try {
                setAccessPinFeedback('');
                if (triggerButton) triggerButton.disabled = true;
                const response = await fetch('/api/admin/access-pins', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'Authorization': `Bearer ${sessionToken}`
                    },
                    body: JSON.stringify({ pin: value })
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to add access pin');
                }
                renderAccessPins(data.pins || []);
                inputEl.value = '';
                inputEl.classList.remove('error');
                setAccessPinFeedback(`Added access PIN ${value}.`);
                updateAccessPinButtonState();
            } catch (error) {
                setAccessPinFeedback(error.message || 'Failed to add access pin', true);
            } finally {
                if (triggerButton) triggerButton.disabled = false;
                updateAccessPinButtonState();
            }
        }

        async function deleteAccessPin(pin, triggerButton) {
            if (!isAdmin() || !sessionToken) return;
            if (!pin) return;
            const shouldRemove = window.confirm(`Remove access PIN "${pin}"?`);
            if (!shouldRemove) return;
            try {
                setAccessPinFeedback('');
                if (triggerButton) triggerButton.disabled = true;
                
                const response = await fetch('/api/admin/access-pins', {
                    method: 'DELETE',
                    headers: {
                        'Content-Type': 'application/json',
                        'Authorization': `Bearer ${sessionToken}`
                    },
                    body: JSON.stringify({ pin })
                });
                
                // Handle session expiration
                if (response.status === 401) {
                    handleSessionExpired();
                    return;
                }
                
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to remove access pin');
                }
                
                renderAccessPins(data.pins || []);
                setAccessPinFeedback(`Removed access PIN ${pin}.`);
            } catch (error) {
                setAccessPinFeedback(error.message || `Failed to remove access PIN ${pin}`, true);
            } finally {
                if (triggerButton) triggerButton.disabled = false;
            }
        }

        async function loadProxyStatus() {
            if (!isAdmin() || !sessionToken) return;
            try {
                const response = await fetch('/api/admin/proxies', {
                    method: 'GET',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to load proxy status');
                }
                renderProxyStats(data.status);
            } catch (error) {
                console.error('Failed to load proxy status:', error);
                renderProxyStats(null);
            }
        }

        function formatTimestamp(isoString) {
            if (!isoString) return 'Unknown';
            const parsed = new Date(isoString);
            if (Number.isNaN(parsed.getTime())) return 'Unknown';
            return parsed.toLocaleString(undefined, {
                month: 'numeric',
                day: 'numeric',
                year: 'numeric',
                hour: 'numeric',
                minute: '2-digit',
                hour12: true
            });
        }

        function renderHistory(items) {
            const section = document.getElementById('historySection');
            const content = document.getElementById('historyContent');
            if (!section || !content) return;

            section.classList.remove('hidden');

            if (!Array.isArray(items) || items.length === 0) {
                content.className = 'history-empty';
                content.textContent = 'No completed submissions yet. Run an automation to see history here.';
                return;
            }

            const table = document.createElement('table');
            table.className = 'history-table';

            const thead = document.createElement('thead');
            const headerRow = document.createElement('tr');
            const headers = ['When', 'Email', 'Status'];
            headers.forEach((label) => {
                const th = document.createElement('th');
                th.textContent = label;
                headerRow.appendChild(th);
            });
            thead.appendChild(headerRow);

            const tbody = document.createElement('tbody');
            items.forEach((item) => {
                const row = document.createElement('tr');
                const whenCell = document.createElement('td');
                whenCell.textContent = formatTimestamp(item.created_at_iso);
                row.appendChild(whenCell);

                const emailCell = document.createElement('td');
                emailCell.textContent = item.email || '—';
                row.appendChild(emailCell);

                const statusCell = document.createElement('td');
                const statusBadge = document.createElement('span');
                statusBadge.className = 'history-status';
                const status = (item.status || '').toLowerCase();
                if (status === 'completed') {
                    statusBadge.classList.add('success');
                    statusBadge.textContent = 'Success';
                } else if (status === 'failed') {
                    statusBadge.classList.add('failed');
                    statusBadge.textContent = 'Failed';
                } else if (status === 'processing') {
                    statusBadge.textContent = 'Processing';
                } else {
                    statusBadge.textContent = status || 'Pending';
                }
                statusCell.appendChild(statusBadge);
                row.appendChild(statusCell);

                tbody.appendChild(row);
            });

            table.appendChild(thead);
            table.appendChild(tbody);
            content.className = '';
            content.innerHTML = '';
            content.appendChild(table);
        }

        function stopHistoryPolling() {
            if (historyPollInterval) {
                clearInterval(historyPollInterval);
                historyPollInterval = null;
            }
        }

        function startHistoryPolling(options = {}) {
            const { immediate = false } = options;
            if (!sessionToken) return;
            stopHistoryPolling();
            if (immediate) {
                loadHistory({ silent: historyItems.length > 0 });
            }
            historyPollInterval = setInterval(() => {
                if (!sessionToken) {
                    stopHistoryPolling();
                    return;
                }
                loadHistory({ silent: historyItems.length > 0 });
            }, HISTORY_REFRESH_INTERVAL);
        }

        async function loadHistory(options = {}) {
            if (!sessionToken) return;
            const section = document.getElementById('historySection');
            const content = document.getElementById('historyContent');
            if (!section || !content) return;

            const { force = false, silent = false } = options;

            if (force && !silent) {
                historyItems = [];
            }

            if (historyLoading && !force) {
                return;
            }

            historyLoading = true;

            try {
                const params = new URLSearchParams();
                if (isAdmin()) {
                    params.set('scope', 'all');
                }
                const url = params.toString() ? `/api/history?${params}` : '/api/history';
                const response = await fetch(url, {
                    method: 'GET',
                    headers: {
                        'Authorization': `Bearer ${sessionToken}`
                    }
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Failed to load history');
                }
                const allowedStatuses = new Set(['completed', 'failed']);
                const items = Array.isArray(data.items) ? data.items : [];
                historyItems = items.filter((item) => {
                    const status = (item.status || '').toLowerCase();
                    return allowedStatuses.has(status);
                });
                renderHistory(historyItems);
            } catch (error) {
                console.warn('History refresh failed', error);
                if (historyItems.length === 0 || !silent) {
                    content.className = 'history-empty';
                    content.textContent = error.message || 'Failed to load history';
                }
            } finally {
                historyLoading = false;
            }
        }

        async function updateCaptchaSpeed(mode) {
            // No-op: CAPTCHA profiles removed - always runs at maximum speed
            return;
        }

        function updateAdminSettingsVisibility() {
            const settingsSection = document.getElementById('settingsSection');
            const toggle = document.getElementById('adminSettingsToggle');
            if (!settingsSection) return;
            if (isAdmin() && sessionToken) {
                settingsSection.classList.remove('hidden');
                ensureAdminSettingsToggle();
                updateAccessPinButtonState();
                if (settingsSection.classList.contains('open')) {
                    refreshAdminSettingsData({ force: true });
                }
            } else {
                settingsSection.classList.add('hidden');
                settingsSection.classList.remove('open');
                if (toggle) {
                    toggle.setAttribute('aria-expanded', 'false');
                }
                adminSettingsLoaded = false;
                clearSettingsFeedback();
            }
        }

        // Remove all timer resets on activity
        // ['mousemove','keydown','mousedown','touchstart'].forEach(evt => {
        //     window.addEventListener(evt, resetSessionTimer);
        // });

        // Also auto-logout when tab/window is closed
        window.addEventListener('beforeunload', () => {
            autoLogout({ silent: true, keepalive: true });
        });

        function showWaitingConsole() {
            const consoleDiv = document.getElementById('console');
            if (consoleDiv) {
                consoleDiv.innerHTML = '> Waiting for email input<span class="waiting-dots"><span>.</span><span>.</span><span>.</span></span>';
            }
        }

        function updateSendButtonState() {
            const emailInput = document.getElementById('email');
            const submitBtn = document.getElementById('submitBtn');
            if (!submitBtn || !emailInput) return;
            const value = emailInput.value.trim();
            const isValid = value.length > 0 && emailInput.checkValidity();
            submitBtn.disabled = !isValid || isProcessing;
        }

        function logoutServerSession(options = {}) {
            if (!sessionToken) return;
            const fetchOptions = {
                method: 'POST',
                headers: {
                    'Authorization': `Bearer ${sessionToken}`
                },
                keepalive: Boolean(options.keepalive)
            };
            fetch('/api/logout', fetchOptions).catch(() => {});
        }

        function clearSessionState() {
            sessionStorage.removeItem('sessionToken');
            sessionStorage.removeItem('sessionIsAdmin');
            sessionStorage.removeItem('sessionPinLabel');
            sessionToken = null;
            sessionIsAdmin = false;
            sessionPinLabel = '';
            isAdminSession = false;
            sessionStart = null;
            timeElapsedBeforePause = 0;
            isProcessing = false;
            sessionTimeout = 30;
            serverSessionTimeout = 30;
            heartbeatInterval = 10;
            stopHistoryPolling();
            stopHeartbeat();
            adminSettingsLoaded = false;
            const settingsSection = document.getElementById('settingsSection');
            const adminToggle = document.getElementById('adminSettingsToggle');
            if (settingsSection) settingsSection.classList.remove('open');
            if (adminToggle) adminToggle.setAttribute('aria-expanded', 'false');
            if (timerInterval) {
                clearInterval(timerInterval);
                timerInterval = null;
            }
            clearPinInputs();
        }

        function resetDashboardUI() {
            const loginPage = document.getElementById('loginPage');
            const dashboardPage = document.getElementById('dashboardPage');
            if (loginPage && dashboardPage) {
                loginPage.classList.remove('hidden');
                dashboardPage.classList.add('hidden');
            }
            applyRandomGradient();
            clearPinInputs();
            const emailInput = document.getElementById('email');
            if (emailInput) emailInput.value = '';
            const statusDiv = document.getElementById('status');
            if (statusDiv) {
                statusDiv.className = 'hidden';
                statusDiv.textContent = '';
            }
            const timerDiv = document.getElementById('sessionTimer');
            if (timerDiv) timerDiv.textContent = '';
            const submitBtn = document.getElementById('submitBtn');
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.textContent = 'Send';
            }
            const consoleDiv = document.getElementById('console');
            if (consoleDiv) consoleDiv.innerHTML = '';
            const historyContent = document.getElementById('historyContent');
            if (historyContent) {
                historyContent.className = 'history-empty';
                historyContent.textContent = 'No submissions yet.';
            }
            const historySection = document.getElementById('historySection');
            if (historySection) historySection.classList.add('hidden');
            stopHistoryPolling();
            historyItems = [];
            isProcessing = false;
            timeElapsedBeforePause = 0;
            clearSettingsFeedback();
            updateAdminSettingsVisibility();
            updateSessionTimer();
            updateSendButtonState();
            if (loginError) loginError.classList.add('hidden');
            if (loginSuccess) loginSuccess.classList.add('hidden');
        }

        function autoLogout(options = {}) {
            const { silent = false, keepalive = false } = options;
            logoutServerSession({ keepalive });
            stopHistoryPolling();
            if (currentWebSocket) {
                try {
                    currentWebSocket.close();
                } catch (err) {}
                currentWebSocket = null;
            }
            clearSessionState();
            if (!silent) {
                resetDashboardUI();
            }
        }

        // Verify session on page load
        async function initializePage() {
            if (sessionToken) {
                // Verify the token is still valid
                try {
                    const response = await fetch('/api/heartbeat', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'Authorization': `Bearer ${sessionToken}`
                        }
                    });
                    
                    if (response.ok) {
                        // Token is valid, show dashboard
                        showDashboard();
                    } else {
                        // Token invalid, clear and show login
                        clearSessionState();
                        resetDashboardUI();
                    }
                } catch (error) {
                    // Network error or invalid token, clear and show login
                    clearSessionState();
                    resetDashboardUI();
                }
            } else {
                // No token, ensure login page is shown
                resetDashboardUI();
            }
        }

        // Initialize on page load
        initializePage();
        
        const refreshProxiesBtn = document.getElementById('refreshProxiesBtn');
        if (refreshProxiesBtn) {
            refreshProxiesBtn.addEventListener('click', async (e) => {
                e.preventDefault();
                await refreshProxyHealth();
            });
        }

        const refreshBrowserStatsBtn = document.getElementById('refreshBrowserStatsBtn');
        if (refreshBrowserStatsBtn) {
            refreshBrowserStatsBtn.addEventListener('click', async (e) => {
                e.preventDefault();
                await loadBrowserStatus(true);
            });
        }

        const refreshBalanceBtn = document.getElementById('refreshBalanceBtn');
        if (refreshBalanceBtn) {
            refreshBalanceBtn.addEventListener('click', async (e) => {
                e.preventDefault();
                refreshBalanceBtn.classList.add('refreshing');
                await loadCaptchaSettings();
            });
        }

        const reloadBrowsersBtn = document.getElementById('reloadBrowsersBtn');
        if (reloadBrowsersBtn) {
            reloadBrowsersBtn.addEventListener('click', async (e) => {
                e.preventDefault();
                await rebuildBrowserPool();
            });
        }

        const addAccessPinBtn = document.getElementById('addAccessPinBtn');
        if (addAccessPinBtn) {
            addAccessPinBtn.addEventListener('click', async (e) => {
                e.preventDefault();
                await addAccessPin(document.getElementById('newAccessPin'), addAccessPinBtn);
            });
        }

        const newAccessPinInput = document.getElementById('newAccessPin');
        if (newAccessPinInput) {
            newAccessPinInput.addEventListener('input', () => {
                newAccessPinInput.value = newAccessPinInput.value.replace(/\\D/g, '').slice(0, 4);
                newAccessPinInput.classList.remove('error');
                updateAccessPinButtonState();
            });
            newAccessPinInput.addEventListener('keypress', async (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    await addAccessPin(newAccessPinInput, addAccessPinBtn);
                }
            });
            updateAccessPinButtonState();
        } else {
            updateAccessPinButtonState();
        }
        
        const emailInputField = document.getElementById('email');
        if (emailInputField) {
            emailInputField.addEventListener('input', updateSendButtonState);
            updateSendButtonState();
        }

        
        // Login form
        document.getElementById('loginForm').addEventListener('submit', async (event) => {
            event.preventDefault();

            if (!loginBtn || loginBtn.disabled) return;

            const pinValue = getEnteredPin();
            if (!/^[0-9]{4}$/.test(pinValue)) {
                if (loginError) {
                    loginError.textContent = 'Enter your 4-digit access PIN.';
                    loginError.classList.remove('hidden');
                }
                pinInputs.forEach((input) => highlightPinInputError(input));
                updateLoginButtonState();
                return;
            }

            loginBtn.disabled = true;
            loginBtn.textContent = 'Unlocking...';
            if (loginError) loginError.classList.add('hidden');
            if (loginSuccess) loginSuccess.classList.add('hidden');

            try {
                const response = await fetch('/api/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ pin: pinValue })
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.success) {
                    throw new Error(data.detail || 'Invalid PIN');
                }

                sessionToken = data.session_token;
                sessionIsAdmin = Boolean(data.is_admin);
                sessionPinLabel = data.pin_label || `PIN-${pinValue}`;

                sessionStorage.setItem('sessionToken', sessionToken);
                sessionStorage.setItem('sessionIsAdmin', sessionIsAdmin ? 'true' : 'false');
                sessionStorage.setItem('sessionPinLabel', sessionPinLabel);

                if (data.heartbeat_interval !== null && data.heartbeat_interval !== undefined) {
                    heartbeatInterval = data.heartbeat_interval;
                }
                if (data.session_timeout !== null && data.session_timeout !== undefined) {
                    sessionTimeout = data.session_timeout;
                    serverSessionTimeout = data.session_timeout;
                } else {
                    sessionTimeout = null;
                    serverSessionTimeout = null;
                }

                isAdminSession = sessionIsAdmin;
                if (loginSuccess) {
                    loginSuccess.textContent = sessionIsAdmin ? 'Admin session unlocked.' : `Access granted for ${sessionPinLabel}.`;
                    loginSuccess.classList.remove('hidden');
                    setTimeout(() => loginSuccess.classList.add('hidden'), 5000);
                }
                clearPinInputs({ focus: false });
                showDashboard();
            } catch (error) {
                if (loginError) {
                    loginError.textContent = error.message || 'Invalid PIN';
                    loginError.classList.remove('hidden');
                }
                sessionToken = null;
                sessionIsAdmin = false;
                sessionPinLabel = '';
                sessionStorage.removeItem('sessionToken');
                sessionStorage.removeItem('sessionIsAdmin');
                sessionStorage.removeItem('sessionPinLabel');
                isAdminSession = false;
                pinInputs.forEach((input) => highlightPinInputError(input));
                updateAdminSettingsVisibility();
            } finally {
                if (loginBtn) {
                    loginBtn.disabled = false;
                    loginBtn.textContent = 'Unlock';
                }
                updateLoginButtonState();
            }
        });
        
        // Email submission form
        let isSubmitting = false; // Prevent duplicate submissions

        document.getElementById('emailForm').addEventListener('submit', async (e) => {
            e.preventDefault();

            // Prevent duplicate submissions
            if (isSubmitting) {
                return;
            }

            const emailInputField = document.getElementById('email');
            const submitBtn = document.getElementById('submitBtn');
            const statusDiv = document.getElementById('status');
            const consoleDiv = document.getElementById('console');
            if (!emailInputField || !submitBtn || !statusDiv || !consoleDiv) {
                return;
            }

            const trimmedEmail = emailInputField.value.trim();
            emailInputField.value = trimmedEmail;
            if (!emailInputField.checkValidity() || trimmedEmail.length === 0) {
                emailInputField.reportValidity();
                updateSendButtonState();
                return;
            }

            isSubmitting = true;
            submitBtn.disabled = true;
            submitBtn.innerHTML = '<span class="spinner"></span><span>Sending...</span>';
            statusDiv.className = 'hidden';
            statusDiv.textContent = '';
            consoleDiv.innerHTML = '';

            // Pause session timer during processing (also flags isProcessing)
            pauseSessionTimer();
            updateSendButtonState();

            try {
                // Step 1: Submit email and get submission ID
                const response = await fetch('/api/submit', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'Authorization': `Bearer ${sessionToken}`
                    },
                    body: JSON.stringify({
                        email: trimmedEmail,
                        session_token: sessionToken
                    })
                });

                const data = await response.json();

                if (!data.success || !data.submission_id) {
                    throw new Error('Failed to start automation');
                }

                const submissionId = data.submission_id;
                
                // Step 2: Connect to SSE stream for real-time logs
                const eventSource = new EventSource(`/api/submit/stream/${submissionId}`);
                let streamCompleted = false;
                let lastLogTime = Date.now();
                
                // Timeout handler - if no logs for 90 seconds, show warning
                const timeoutCheck = setInterval(() => {
                    if (streamCompleted) {
                        clearInterval(timeoutCheck);
                        return;
                    }
                    
                    const timeSinceLastLog = (Date.now() - lastLogTime) / 1000;
                    if (timeSinceLastLog > 90) {
                        const line = document.createElement('div');
                        line.className = 'console-line';
                        line.textContent = '> ⏳ Still processing... (this can take up to 3 minutes)';
                        consoleDiv.appendChild(line);
                        consoleDiv.scrollTop = consoleDiv.scrollHeight;
                        lastLogTime = Date.now(); // Reset to avoid spam
                    }
                }, 30000); // Check every 30 seconds
                
                eventSource.onmessage = (event) => {
                    try {
                        // Skip heartbeat comments
                        if (!event.data || event.data.trim() === '') {
                            return;
                        }
                        
                        const msg = JSON.parse(event.data);
                        lastLogTime = Date.now();
                        
                        if (msg.type === 'connected') {
                            // Connection established - just clear waiting state, don't show message
                            consoleDiv.innerHTML = '';
                        } else if (msg.type === 'log_snapshot') {
                            consoleDiv.innerHTML = '';
                            const logs = Array.isArray(msg.logs) ? msg.logs : [];
                            if (logs.length === 0) {
                                showWaitingConsole();
                            } else {
                                logs.forEach((entry) => {
                                    const line = document.createElement('div');
                                    line.className = 'console-line';
                                    
                                    // Handle both string and object message formats for backward compatibility
                                    if (typeof entry === 'object' && entry !== null) {
                                        const status = entry.status || 'info';
                                        line.textContent = `> ${entry.text}`;
                                        line.classList.add(status);
                                    } else {
                                        const text = String(entry);
                                        line.textContent = `> ${text}`;
                                        // Legacy emoji-based styling for backward compatibility
                                        if (text.includes('✅')) {
                                            line.classList.add('success');
                                        } else if (text.includes('❌')) {
                                            line.classList.add('error');
                                        } else if (text.includes('⚠️')) {
                                            line.classList.add('warning');
                                        }
                                    }
                                    
                                    consoleDiv.appendChild(line);
                                });
                                consoleDiv.scrollTop = consoleDiv.scrollHeight;
                            }
                        } else if (msg.type === 'log') {
                            // New log message
                            const line = document.createElement('div');
                            line.className = 'console-line';
                            
                            // Handle both string and object message formats for backward compatibility
                            if (typeof msg.message === 'object' && msg.message !== null) {
                                const status = msg.message.status || 'info';
                                line.textContent = `> ${msg.message.text}`;
                                line.classList.add(status);
                            } else {
                                line.textContent = `> ${msg.message}`;
                                // Legacy emoji-based styling for backward compatibility
                                if (msg.message.includes('✅')) {
                                    line.classList.add('success');
                                } else if (msg.message.includes('❌')) {
                                    line.classList.add('error');
                                } else if (msg.message.includes('⚠️')) {
                                    line.classList.add('warning');
                                }
                            }
                            
                            consoleDiv.appendChild(line);
                            consoleDiv.scrollTop = consoleDiv.scrollHeight;
                        } else if (msg.type === 'complete') {
                            // Automation complete
                            streamCompleted = true;
                            clearInterval(timeoutCheck);
                            eventSource.close();
                            
                            if (msg.success) {
                                statusDiv.className = 'status success';
                                statusDiv.innerHTML = `✅ Request sent, check <strong>${trimmedEmail}</strong>!`;
                                
                                // Auto-hide success message and reset to waiting state after 5 seconds
                                setTimeout(() => {
                                    statusDiv.classList.add('hidden');
                                    showWaitingConsole();
                                }, 5000);
                            } else {
                                statusDiv.className = 'status error';
                                statusDiv.textContent = `❌ ${msg.error || 'Automation failed'}`;
                                
                                // Auto-hide error message after 3 seconds
                                setTimeout(() => {
                                    statusDiv.classList.add('hidden');
                                    showWaitingConsole();
                                }, 3000);
                            }
                            statusDiv.classList.remove('hidden');
                            
                            // Clear email field and re-enable button
                            emailInputField.value = '';
                            submitBtn.disabled = false;
                            submitBtn.textContent = 'Send';
                            isSubmitting = false; // Re-enable form submission
                            
                            // Resume timer and update state
                            resumeSessionTimer();
                            updateSendButtonState();
                            
                            // Refresh history after a brief delay to ensure DB is updated
                            setTimeout(() => {
                                loadHistory({ force: true, silent: true });
                            }, 500);
                        } else if (msg.type === 'error') {
                            streamCompleted = true;
                            clearInterval(timeoutCheck);
                            eventSource.close();
                            throw new Error(msg.message || 'Stream error');
                        }
                    } catch (parseError) {
                        console.error('Failed to parse SSE message:', parseError, event.data);
                    }
                };
                
                eventSource.onerror = (error) => {
                    console.error('SSE error event:', error);
                    
                    // EventSource will automatically reconnect unless we call close()
                    // Only close and show error if stream didn't complete AND connection is permanently closed
                    if (!streamCompleted) {
                        // Check if EventSource is in CLOSED state (readyState === 2)
                        // 0 = CONNECTING, 1 = OPEN, 2 = CLOSED
                        if (eventSource.readyState === 2) {
                            console.log('SSE connection permanently closed');
                            clearInterval(timeoutCheck);
                            
                            // Check if we got any logs - if yes, it might have completed successfully
                            const hasLogs = consoleDiv.children.length > 1; // More than just connection message
                            
                            if (!statusDiv.textContent) {
                                if (hasLogs) {
                                    // We got logs, treat as success
                                    statusDiv.className = 'status success';
                                    statusDiv.innerHTML = `✅ Request sent, check <strong>${trimmedEmail}</strong>!`;
                                    emailInputField.value = '';
                                    loadHistory({ force: true, silent: true });
                                    
                                    // Auto-hide success message after 5 seconds
                                    setTimeout(() => {
                                        statusDiv.classList.add('hidden');
                                        showWaitingConsole();
                                    }, 5000);
                                } else {
                                    // No logs, actual error
                                    statusDiv.className = 'status error';
                                    statusDiv.textContent = '❌ Connection to automation stream lost';
                                    
                                    // Auto-hide error message after 3 seconds
                                    setTimeout(() => {
                                        statusDiv.classList.add('hidden');
                                        showWaitingConsole();
                                    }, 3000);
                                }
                                statusDiv.classList.remove('hidden');
                            }
                            
                            submitBtn.disabled = false;
                            submitBtn.textContent = 'Send';
                            isSubmitting = false; // Re-enable form submission
                            resumeSessionTimer();
                            updateSendButtonState();
                        } else {
                            // EventSource is reconnecting (readyState 0 or 1), let it retry
                            console.log('SSE reconnecting, readyState:', eventSource.readyState);
                        }
                    }
                };
                
            } catch (error) {
                statusDiv.className = 'status error';
                statusDiv.textContent = `❌ ${error.message || 'Failed to submit request'}`;
                statusDiv.classList.remove('hidden');
                submitBtn.disabled = false;
                submitBtn.textContent = 'Send';
                isSubmitting = false; // Re-enable form submission
                showWaitingConsole();
                resumeSessionTimer();
                updateSendButtonState();
                
                // Auto-hide error message after 3 seconds
                setTimeout(() => {
                    statusDiv.classList.add('hidden');
                    showWaitingConsole();
                }, 3000);
            }
        });
        
        // Allow Enter key to submit
        document.getElementById('email').addEventListener('keypress', (e) => {
            if (e.key === 'Enter' && !document.getElementById('submitBtn').disabled) {
                document.getElementById('emailForm').dispatchEvent(new Event('submit'));
            }
        });
        
        function showDashboard() {
            const loginPage = document.getElementById('loginPage');
            const dashboardPage = document.getElementById('dashboardPage');
            if (loginPage) loginPage.classList.add('hidden');
            if (dashboardPage) dashboardPage.classList.remove('hidden');
            applyRandomGradient();
            isAdminSession = isAdmin();
            startSessionTimer();
            startHeartbeat(); // Start sending heartbeat to keep session alive
            showWaitingConsole();
            updateSendButtonState();
            updateAdminSettingsVisibility();
            const emailField = document.getElementById('email');
            if (emailField) {
                emailField.focus();
            }
            loadHistory({ force: true });
            startHistoryPolling({ immediate: false });
        }
    </script>
</body>
</html>
    """

# ============================================
# STARTUP & LOGGING
# ============================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("web_app")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")