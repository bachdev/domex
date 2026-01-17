"""
Domain availability checker using RDAP API with HTTP proxy support.
RDAP (Registration Data Access Protocol) is the modern REST-based replacement for WHOIS.
"""

import json
import time
from pathlib import Path
from typing import Optional, List, Dict
from dataclasses import dataclass

import requests


def _proxy_to_url(proxy: Dict) -> Optional[Dict[str, str]]:
    """Convert proxy dict {host, port, user, pass} to requests format."""
    try:
        host = proxy.get('host') or proxy.get('ip')
        port = proxy.get('port')
        user = proxy.get('user') or proxy.get('username')
        password = proxy.get('pass') or proxy.get('password')

        if not host or not port:
            return None

        if user and password:
            proxy_url = f"http://{user}:{password}@{host}:{port}"
        else:
            proxy_url = f"http://{host}:{port}"

        return {"http": proxy_url, "https": proxy_url}
    except:
        return None


def load_proxies(proxy_file: str = "proxy.txt") -> List[Dict[str, str]]:
    """
    Load HTTP proxies from .env (PROXY_LIST as JSON array) or fallback to proxy.txt.

    .env format (JSON array):
        PROXY_LIST=[{"host":"ip","port":"port","user":"user","pass":"pass"}]

    proxy.txt format (one per line):
        ip:port:user:pass

    Returns:
        List of proxy dicts for requests library: {"http": url, "https": url}
    """
    proxies = []

    # Try loading from .env first (JSON format)
    env_path = Path(".env")
    if env_path.exists():
        with open(env_path, 'r') as f:
            for line in f:
                if line.startswith('PROXY_LIST='):
                    json_str = line.split('=', 1)[1].strip()
                    try:
                        proxy_list = json.loads(json_str)
                        for p in proxy_list:
                            proxy = _proxy_to_url(p)
                            if proxy:
                                proxies.append(proxy)
                        if proxies:
                            return proxies
                    except json.JSONDecodeError:
                        pass

    # Fallback to proxy.txt (line format: ip:port:user:pass)
    proxy_path = Path(proxy_file)
    if proxy_path.exists():
        with open(proxy_path, 'r') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split(':')
                if len(parts) >= 4:
                    proxy_url = f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
                    proxies.append({"http": proxy_url, "https": proxy_url})
                elif len(parts) == 2:
                    proxy_url = f"http://{parts[0]}:{parts[1]}"
                    proxies.append({"http": proxy_url, "https": proxy_url})

    return proxies


# RDAP servers for common TLDs
RDAP_SERVERS = {
    "com": "https://rdap.verisign.com/com/v1/domain/",
    "net": "https://rdap.verisign.com/net/v1/domain/",
    "org": "https://rdap.publicinterestregistry.org/rdap/domain/",
    "info": "https://rdap.afilias.net/rdap/info/domain/",
    "biz": "https://rdap.nic.biz/domain/",
    "io": "https://rdap.nic.io/domain/",
    "co": "https://rdap.nic.co/domain/",
    "me": "https://rdap.nic.me/domain/",
    "tv": "https://rdap.nic.tv/domain/",
}

# Fallback RDAP bootstrap
RDAP_BOOTSTRAP = "https://rdap.org/domain/"


@dataclass
class CheckResult:
    """Result of a domain availability check."""
    domain: str
    available: bool
    error: Optional[str] = None


class WhoisChecker:
    """RDAP-based domain availability checker with rate limiting and HTTP proxy support."""

    def __init__(self, rate_limit: float = 5.0, proxy_file: str = "proxy.txt"):
        """
        Initialize checker with optional HTTP proxy support.

        Args:
            rate_limit: Max requests per second (default: 5)
            proxy_file: Path to proxy list file (default: proxy.txt)
        """
        self.rate_limit = rate_limit
        self.min_interval = 1.0 / rate_limit
        self.last_request_time = 0.0

        # Load proxies
        self.proxies = load_proxies(proxy_file)
        self.proxy_index = 0
        self.use_proxy = len(self.proxies) > 0

        # Session for connection reuse
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/rdap+json, application/json",
            "User-Agent": "DomainChecker/1.0"
        })

        # Track working proxies
        self.working_proxies = []
        self.proxies_checked = False

        if self.use_proxy:
            print(f"Loaded {len(self.proxies)} proxies from {proxy_file}")

    def _check_proxy(self, proxy: Dict[str, str]) -> bool:
        """Test if proxy works by requesting google.com."""
        try:
            response = self.session.get(
                "https://www.google.com",
                proxies=proxy,
                timeout=5
            )
            return response.status_code == 200
        except:
            return False

    def _validate_proxies(self) -> None:
        """Check all proxies and keep only working ones."""
        if self.proxies_checked:
            return

        print("Checking proxies...")
        for proxy in self.proxies:
            proxy_addr = proxy['http'].split('@')[1] if '@' in proxy['http'] else proxy['http']
            if self._check_proxy(proxy):
                self.working_proxies.append(proxy)
                print(f"  [OK] {proxy_addr}")
            else:
                print(f"  [FAIL] {proxy_addr}")

        self.proxies_checked = True
        self.proxies = self.working_proxies
        self.use_proxy = len(self.proxies) > 0

        if self.use_proxy:
            print(f"Using {len(self.proxies)} working proxies")
        else:
            print("No working proxies, continuing without proxy")

    def _get_next_proxy(self) -> Dict[str, str]:
        """Get next proxy using round-robin rotation."""
        proxy = self.proxies[self.proxy_index]
        self.proxy_index = (self.proxy_index + 1) % len(self.proxies)
        return proxy

    def _get_rdap_url(self, domain: str) -> str:
        """Get RDAP server URL for domain's TLD."""
        tld = domain.split('.')[-1].lower()
        base_url = RDAP_SERVERS.get(tld, RDAP_BOOTSTRAP)
        return f"{base_url}{domain}"

    def _rate_limit_wait(self) -> None:
        """Wait to respect rate limit."""
        elapsed = time.time() - self.last_request_time
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self.last_request_time = time.time()

    def check_domain(self, domain: str, max_retries: int = 3) -> CheckResult:
        """
        Check if a domain is available using RDAP API.

        Args:
            domain: Domain name to check (e.g., "example.com")
            max_retries: Max proxy retries on failure (default: 3)

        Returns:
            CheckResult with availability status
        """
        # Validate proxies on first call
        if self.proxies and not self.proxies_checked:
            self._validate_proxies()

        self._rate_limit_wait()
        url = self._get_rdap_url(domain)

        last_error = None
        retries = max_retries if self.use_proxy else 1

        for attempt in range(retries):
            proxies = self._get_next_proxy() if self.use_proxy else None

            try:
                response = self.session.get(url, proxies=proxies, timeout=10)

                # 200 = domain exists (taken)
                if response.status_code == 200:
                    return CheckResult(domain=domain, available=False)

                # 404 = domain not found (available)
                if response.status_code == 404:
                    return CheckResult(domain=domain, available=True)

                # 503 = proxy issue, try next proxy
                if response.status_code == 503 and attempt < retries - 1:
                    continue

                # Other status codes
                return CheckResult(
                    domain=domain,
                    available=False,
                    error=f"HTTP {response.status_code}"
                )

            except requests.exceptions.Timeout:
                last_error = "Timeout"
                if attempt < retries - 1:
                    continue

            except requests.exceptions.ProxyError:
                last_error = "Proxy error"
                if attempt < retries - 1:
                    continue

            except requests.exceptions.RequestException as e:
                last_error = str(e)
                break

        return CheckResult(domain=domain, available=False, error=last_error)


if __name__ == '__main__':
    # Test the checker
    checker = WhoisChecker(rate_limit=2)

    test_domains = [
        'google.com',  # Taken
        'xyzabc123notreal.com',  # Likely available
    ]

    for domain in test_domains:
        result = checker.check_domain(domain)
        status = "AVAILABLE" if result.available else "TAKEN"
        if result.error:
            status += f" (error: {result.error})"
        print(f"{domain}: {status}")
