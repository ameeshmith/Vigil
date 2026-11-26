# SafetyScientist MCP Server package

# Verify HTTPS against the OS certificate store instead of certifi's bundle.
# Needed behind TLS-inspecting antivirus/corporate proxies (e.g. Avast HTTPS
# scanning), whose root CA the OS trusts but certifi does not. Falls back to
# default behaviour if truststore is unavailable.
try:
    import truststore

    truststore.inject_into_ssl()
except Exception:  # pragma: no cover
    pass
