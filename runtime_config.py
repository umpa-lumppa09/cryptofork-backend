"""Deployment origins are configured through Railway Variables."""
import os
from urllib.parse import urlsplit

def normalize_origin(value):
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in ('https', 'http') or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path.strip('/'):
        raise ValueError('Expected an HTTP(S) origin without a path')
    return parsed.scheme + '://' + parsed.netloc.lower()

def site_origin(required=True):
    value = os.getenv('SITE_ORIGIN', '')
    if not value and not required:
        return 'http://localhost:8080'
    return normalize_origin(value)

def allowed_origins():
    values = [site_origin()] + os.getenv('ALLOWED_ORIGINS', '').split(',')
    return list(dict.fromkeys(normalize_origin(value) for value in values if value.strip()))

def public_backend_url():
    return normalize_origin(os.getenv('PUBLIC_BACKEND_URL', ''))
