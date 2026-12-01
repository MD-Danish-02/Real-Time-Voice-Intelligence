"""Short-lived signed tokens for OAuth `state` and per-call webhook URLs (HMAC via the JWT machinery)."""
import base64
import hashlib
import hmac
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional
from urllib.parse import parse_qs, parse_qsl, unquote, unquote_plus, urlparse, urlsplit, urlunsplit

from jose import JWTError, jwt

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger("plivo.signing")


def _plivo_token_diagnostic_fields(token: Optional[str]) -> dict:
    if token is None:
        return {
            "configured": False,
            "length": None,
            "has_leading_or_trailing_whitespace": False,
            "has_surrounding_quotes": False,
            "contains_CR_or_LF": False,
        }
    trimmed = token.strip()
    return {
        "configured": bool(token),
        "length": len(token),
        "has_leading_or_trailing_whitespace": token != trimmed,
        "has_surrounding_quotes": len(trimmed) >= 2
        and trimmed[0] == trimmed[-1]
        and trimmed[0] in ("'", '"'),
        "contains_CR_or_LF": "\r" in token or "\n" in token,
    }


def _log_plivo_token_sanity(
    account_auth_token: Optional[str], main_account_auth_token: Optional[str]
) -> None:
    if not settings.DEBUG:
        return
    logger.debug(
        "plivo_websocket_auth_token_sanity",
        associated=_plivo_token_diagnostic_fields(account_auth_token),
        main=_plivo_token_diagnostic_fields(main_account_auth_token),
        associated_equals_main=account_auth_token == main_account_auth_token,
    )


def diagnose_plivo_websocket_signature_forms(
    account_auth_token: str,
    url: str,
    headers,
    nonce: str,
    *,
    main_account_auth_token: Optional[str] = None,
    method: str = "GET",
) -> None:
    """Log candidate-form match labels in DEBUG mode without changing verification."""
    if not settings.DEBUG or not nonce:
        return

    try:
        urlsplit(url)
    except ValueError:
        logger.debug(
            "plivo_websocket_signature_candidate_diagnostic",
            candidate_matches={},
            diagnostic_input_valid=False,
        )
        return

    candidate_urls = _plivo_websocket_diagnostic_url_candidates(url)

    def get_header(name: str) -> Optional[str]:
        value = headers.get(name)
        if value is not None:
            return value
        try:
            return next(
                (value for key, value in headers.items() if str(key).casefold() == name.casefold()),
                None,
            )
        except (AttributeError, TypeError):
            return None

    candidate_matches = {}
    matched_axes = []
    for version, header_name, token_source, token in (
        ("v3", "X-Plivo-Signature-V3", "associated", account_auth_token),
        (
            "ma_v3",
            "X-Plivo-Signature-Ma-V3",
            "main" if main_account_auth_token is not None else "associated_fallback",
            main_account_auth_token if main_account_auth_token is not None else account_auth_token,
        ),
    ):
        signature_header = get_header(header_name)
        if not signature_header or not token:
            continue
        signatures = [item.strip() for item in signature_header.split(",") if item.strip()]
        token_matches = {}
        for token_variant, candidate_token in _plivo_token_variants(token).items():
            if not candidate_token:
                token_matches[token_variant] = {
                    label: False for label in candidate_urls
                }
                continue
            url_matches = {}
            for label, candidate_url in candidate_urls.items():
                sdk_payload = f"{_normalize_plivo_websocket_url(candidate_url)}.{nonce}"
                expected = base64.b64encode(
                    hmac.new(
                        candidate_token.encode("utf-8"),
                        sdk_payload.encode("utf-8"),
                        hashlib.sha256,
                    ).digest()
                ).decode("ascii")
                matched = any(
                    hmac.compare_digest(expected, candidate) for candidate in signatures
                )
                url_matches[label] = matched
                if matched:
                    scheme, port_label, query_label = label.split("_")
                    matched_axes.append(
                        {
                            "signature_version": version,
                            "token_source": token_source,
                            "token_variant": token_variant,
                            "scheme": scheme,
                            "port": port_label,
                            "query": query_label,
                        }
                    )
            token_matches[token_variant] = url_matches
        candidate_matches[version] = token_matches

    logger.debug(
        "plivo_websocket_signature_candidate_diagnostic",
        candidate_matches=candidate_matches,
        matched_axes=matched_axes,
        diagnostic_input_valid=True,
    )


def _plivo_token_variants(token: str) -> dict[str, str]:
    trimmed = token.strip()
    quote_stripped = trimmed
    if (
        len(trimmed) >= 2
        and trimmed[0] == trimmed[-1]
        and trimmed[0] in ("'", '"')
    ):
        quote_stripped = trimmed[1:-1]
    return {
        "raw": token,
        "whitespace_stripped": trimmed,
        "quote_stripped": quote_stripped,
    }


def _normalize_plivo_websocket_url(url: str) -> str:
    """Normalize a Plivo GET URI as the official Python SDK does."""
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    query_values = parse_qs(parsed.query, keep_blank_values=True)
    query = "&".join(
        f"{key}={value}"
        for key in sorted(query_values)
        for value in sorted(query_values[key])
    )
    normalized = f"{parsed.scheme}://{parsed.netloc}{path}"
    return f"{normalized}?{query}" if query else normalized


def _plivo_websocket_url_candidates(url: str) -> dict[str, str]:
    """Construct HTTPS/WSS candidates with and without the raw query string."""
    parsed = urlsplit(url)
    candidates = {}
    for scheme in ("wss", "https"):
        candidates[f"{scheme}_full_uri"] = urlunsplit(
            (scheme, parsed.netloc, parsed.path, parsed.query, "")
        )
        candidates[f"{scheme}_without_query"] = urlunsplit(
            (scheme, parsed.netloc, parsed.path, "", "")
        )
    return candidates


def _plivo_websocket_diagnostic_url_candidates(url: str) -> dict[str, str]:
    """Create diagnostic-only scheme, authority-port, and query variants."""
    parsed = urlsplit(url)
    try:
        host = parsed.hostname
        if host is None:
            return {}
        display_host = f"[{host}]" if ":" in host else host
        explicit_443_authority = f"{display_host}:443"
    except ValueError:
        return {}

    candidates = {}
    for scheme in ("wss", "https", "ws", "http"):
        for port_label, authority in (
            ("received", parsed.netloc),
            ("explicit443", explicit_443_authority),
        ):
            for query_label, query in (
                ("withquery", parsed.query),
                ("withoutquery", ""),
            ):
                label = f"{scheme}_{port_label}_{query_label}"
                candidates[label] = urlunsplit(
                    (scheme, authority, parsed.path, query, "")
                )
    return candidates


def make_oauth_state(*, tenant_id: uuid.UUID, user_id: uuid.UUID, provider: str) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({"typ": "oauth_state", "tid": str(tenant_id), "uid": str(user_id), "prov": provider,
                       "nonce": uuid.uuid4().hex, "exp": now + timedelta(minutes=10)},
                      settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def read_oauth_state(state: str, *, provider: str) -> tuple[uuid.UUID, uuid.UUID]:
    """Raises ValueError if the state is forged, expired, or was issued for another provider."""
    try:
        data = jwt.decode(state, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
    except JWTError as exc:
        raise ValueError("invalid oauth state") from exc
    if data.get("typ") != "oauth_state" or data.get("prov") != provider:
        raise ValueError("oauth state mismatch")
    return uuid.UUID(data["tid"]), uuid.UUID(data["uid"])


def call_webhook_signature(call_id: uuid.UUID) -> str:
    return hmac.new(settings.JWT_SECRET.encode(), f"call-webhook:{call_id}".encode(), hashlib.sha256).hexdigest()[:40]


def verify_call_webhook_signature(call_id: uuid.UUID, sig: str) -> bool:
    return hmac.compare_digest(call_webhook_signature(call_id), sig or "")


def verify_plivo_signature(
    auth_token: str,
    url: str,
    post_params: Dict[str, str],
    signature: str,
    nonce: Optional[str] = None,
    *,
    version: Optional[str] = None,
    method: str = "POST",
) -> bool:
    """
    Verify Plivo webhook signature.
    
    Supports version-specific V1, V2, and V3 canonicalization. V3 includes
    sorted POST fields before the nonce; V2 signs only the callback URL and nonce.
    """
    if not signature or not auth_token:
        return False

    signatures = [candidate.strip() for candidate in signature.split(",") if candidate.strip()]
    if not signatures:
        return False

    def matches_sha256(message: str) -> bool:
        digest = hmac.new(
            auth_token.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
        ).digest()
        expected = base64.b64encode(digest).decode("ascii")
        return any(hmac.compare_digest(expected, candidate) for candidate in signatures)

    normalized_version = version.lower() if version else None

    if normalized_version == "v3":
        if not nonce:
            return False
        fields = ""
        if method.upper() == "POST":
            fields = "".join(
                f"{key}{value}" for key, value in sorted(post_params.items())
            )
        return matches_sha256(f"{url}{fields}{nonce}")

    if normalized_version == "v2":
        return bool(nonce) and matches_sha256(f"{url}{nonce}")

    if normalized_version not in (None, "v1"):
        return False

    if normalized_version is None and nonce:
        to_sign_nonce = f"{url}{nonce}".encode("utf-8")
        expected_nonce = base64.b64encode(
            hmac.new(auth_token.encode("utf-8"), to_sign_nonce, hashlib.sha256).digest()
        ).decode("utf-8")
        if any(hmac.compare_digest(expected_nonce, candidate) for candidate in signatures):
            return True

    sorted_params = "".join(f"{k}{v}" for k, v in sorted(post_params.items()))
    candidates_to_sign = [f"{url}{sorted_params}"]

    parsed = urlparse(url)
    path_and_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    candidates_to_sign.append(f"{path_and_query}{sorted_params}")

    for text in candidates_to_sign:
        digest_256 = hmac.new(auth_token.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).digest()
        expected_256 = base64.b64encode(digest_256).decode("utf-8")
        if any(hmac.compare_digest(expected_256, candidate) for candidate in signatures):
            return True

        digest_1 = hmac.new(auth_token.encode("utf-8"), text.encode("utf-8"), hashlib.sha1).digest()
        expected_1 = base64.b64encode(digest_1).decode("utf-8")
        if any(hmac.compare_digest(expected_1, candidate) for candidate in signatures):
            return True

    return False


def verify_plivo_websocket_signature(
    account_auth_token: str,
    url: str,
    headers,
    *,
    main_account_auth_token: Optional[str] = None,
    method: str = "GET",
) -> bool:
    """Validate Plivo's SDK-format V3 signature for a TLS WebSocket upgrade."""
    nonce = ""
    _log_plivo_token_sanity(account_auth_token, main_account_auth_token)

    def header(name: str) -> Optional[str]:
        value = headers.get(name)
        if value is not None:
            return value
        try:
            return next(
                (value for key, value in headers.items() if str(key).casefold() == name.casefold()),
                None,
            )
        except (AttributeError, TypeError):
            return None

    def log_rejection(
        *, reason: str, canonical: Optional[str] = None,
        expected_fingerprints: Optional[dict] = None,
        received_fingerprints: Optional[dict] = None,
    ) -> None:
        if not settings.DEBUG:
            return
        try:
            received_header_names = sorted(str(name) for name in headers.keys())
        except (AttributeError, TypeError):
            received_header_names = []
        canonical_url = None
        try:
            metadata_url = urlsplit(url)
            query_keys = sorted(
                {
                    key[:64]
                    for key, _value in parse_qsl(metadata_url.query, keep_blank_values=True)
                    if key and key.isascii() and all(char.isalnum() or char in "_.-" for char in key)
                }
            )
            url_scheme = metadata_url.scheme
            url_host = metadata_url.hostname
            url_path_length = len(metadata_url.path)
            url_without_query_length = len(
                urlunsplit(
                    (
                        metadata_url.scheme,
                        metadata_url.netloc,
                        metadata_url.path,
                        "",
                        "",
                    )
                )
            )
            raw_sig_values = [
                raw_value
                for part in metadata_url.query.split("&")
                if "=" in part
                for raw_key, raw_value in (part.split("=", 1),)
                if unquote_plus(raw_key) == "sig"
            ]
            sig_value_has_url_encoded_characters = any(
                any(
                    raw_value[index] == "%"
                    and index + 2 < len(raw_value)
                    and all(
                        char in "0123456789abcdefABCDEF"
                        for char in raw_value[index + 1 : index + 3]
                    )
                    for index in range(len(raw_value))
                )
                for raw_value in raw_sig_values
            )
        except ValueError:
            query_keys = []
            url_scheme = None
            url_host = None
            url_path_length = None
            url_without_query_length = None
            sig_value_has_url_encoded_characters = False
        signed_url = url
        if canonical is not None:
            signed_url = canonical[: -(len(nonce) + 1)] if nonce else canonical

        # Log without secret values
        try:
            parsed_url = urlsplit(signed_url)
            redacted_fields = []
            for field in parsed_url.query.split("&") if parsed_url.query else []:
                key, separator, _value = field.partition("=")
                redacted_fields.append(f"{key}=[redacted]" if separator else key)
            safe_host = parsed_url.hostname or ""
            if parsed_url.port is not None:
                safe_host = f"{safe_host}:{parsed_url.port}"
            canonical_url = urlunsplit(
                (parsed_url.scheme, safe_host, parsed_url.path,
                 "&".join(redacted_fields), "")
            )
        except ValueError:
            canonical_url = "<invalid>"

        logger.debug(
            "plivo_websocket_signature_diagnostic",
            rejection_reason=reason,
            method=method,
            canonical_url=canonical_url,
            url_scheme=url_scheme,
            url_host=url_host,
            url_path_length=url_path_length,
            query_parameter_count=len(query_keys),
            query_parameter_keys=query_keys,
            canonical_url_length=len(url),
            canonical_url_without_query_length=url_without_query_length,
            canonical_query_length=len(metadata_url.query) if url_without_query_length is not None else None,
            sig_value_has_url_encoded_characters=sig_value_has_url_encoded_characters,
            canonical_length=len(canonical) if canonical is not None else None,
            string_to_sign_sha256_prefix=(
                hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
                if canonical is not None else None
            ),
            received_header_names=received_header_names,
            v3_signature_present=bool(header("X-Plivo-Signature-V3")),
            ma_v3_signature_present=bool(header("X-Plivo-Signature-Ma-V3")),
            nonce_present=bool(header("X-Plivo-Signature-V3-Nonce")),
            associated_auth_token_present=bool(account_auth_token),
            main_auth_token_present=bool(main_account_auth_token),
            main_token_uses_associated_token_fallback=main_account_auth_token is None,
            v3_token_source="associated",
            ma_v3_token_source=(
                "explicit_main" if main_account_auth_token is not None else "associated_fallback"
            ),
            expected_signature_hash_prefixes=expected_fingerprints or {},
            received_signature_hash_prefixes=received_fingerprints or {},
        )

    if method.upper() != "GET":
        log_rejection(reason="wrong_method")
        return False

    parsed_clean = urlparse(url)
    if (
        parsed_clean.scheme.lower() not in ("https", "wss")
        or not parsed_clean.netloc
        or parsed_clean.username
        or parsed_clean.password
        or parsed_clean.fragment
    ):
        log_rejection(reason="invalid_https_request_uri")
        return False

    nonce = header("X-Plivo-Signature-V3-Nonce")
    if not nonce:
        log_rejection(reason="missing_nonce")
        return False

    effective_main_token = (
        main_account_auth_token
        if main_account_auth_token is not None
        else account_auth_token
    )

    candidates = _plivo_websocket_url_candidates(url)
    acceptance_candidates = (
        ("wss", candidates["wss_full_uri"]),
        ("https", candidates["https_full_uri"]),
    )
    expected_fingerprints = {}
    received_fingerprints = {}
    diagnostic_canonical = (
        f"{_normalize_plivo_websocket_url(candidates['https_full_uri'])}.{nonce}"
    )

    for header_name, auth_token in (
        ("X-Plivo-Signature-V3", account_auth_token),
        ("X-Plivo-Signature-Ma-V3", effective_main_token),
    ):
        signature_header = header(header_name)
        if not signature_header:
            continue
        signature_candidates = [candidate.strip() for candidate in signature_header.split(",") if candidate.strip()]
        received_fingerprints[header_name] = [
            hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:12]
            for candidate in signature_candidates
        ]
        if not auth_token:
            continue

        for scheme, candidate_url in acceptance_candidates:
            string_to_sign = f"{_normalize_plivo_websocket_url(candidate_url)}.{nonce}"
            digest = hmac.new(
                auth_token.encode("utf-8"),
                string_to_sign.encode("utf-8"),
                hashlib.sha256,
            ).digest()
            expected = base64.b64encode(digest).decode("ascii")
            expected_fingerprints[f"{header_name}:{scheme}"] = hashlib.sha256(
                expected.encode("utf-8")
            ).hexdigest()[:12]
            if any(hmac.compare_digest(expected, candidate) for candidate in signature_candidates):
                logger.debug(
                    "plivo_websocket_signature_verified",
                    matched_scheme=scheme,
                )
                return True

    diagnose_plivo_websocket_signature_forms(
        account_auth_token,
        url,
        headers,
        nonce,
        main_account_auth_token=main_account_auth_token,
        method=method,
    )
    log_rejection(
        reason="signature_mismatch",
        canonical=diagnostic_canonical,
        expected_fingerprints=expected_fingerprints,
        received_fingerprints=received_fingerprints,
    )
    return False
