# HTTP resource and redirect boundaries

The listener and Flask accept at most 101 MiB per request. Only the signed
release staging route uses that allowance: the ZIP itself is capped at
100 MiB, with 1 MiB reserved for multipart headers and metadata. Ordinary
requests are capped at 3 MiB; imported CSV files are capped at 2 MiB.
Forms have at most 16 parts, and request headers are capped at 64 KiB.
Oversized requests return HTTP 413. The listener also bounds chunked bodies
before Flask receives them. Malformed or expired deploy headers are rejected
before making an application-memory copy of the body, but Waitress may have
already buffered the bounded request. A valid-looking header is not proof
of authentication; the whole body must still pass the deploy HMAC check.

Ordinary outbound HTTP responses, including error bodies, are capped at
8 MiB. Public closings fetches retain their smaller explicit limit. Package
downloads have an explicit 100 MiB cap. These limits complement timeouts;
they do not measure real-network performance.

Automatic redirects stay on the original scheme, hostname and port, with
at most three hops. This preserves configured LAN and public-IP codec
access while refusing cross-origin credential forwarding, HTTPS downgrade,
and internet-feed redirects to another private or public target. If a feed
permanently moves, review and update its configured source URL. The GitHub
release downloader is the deliberate exception: it follows only HTTPS on
the named GitHub API/asset hosts and sends its token only to api.github.com.

Unexpected API failures return a generic message. The server log retains
the exception for diagnosis; response bodies do not echo exception details.
Regression coverage includes real loopback Waitress fixed-length and
chunked requests and a redirect between two independent loopback servers.
