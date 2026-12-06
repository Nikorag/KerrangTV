# Single sign-on (OpenID Connect)

The control room can sign administrators in through any OpenID Connect provider: Keycloak, Authentik, Authelia, Google, Microsoft Entra ID, Okta, Auth0, Zitadel and so on. It sits **alongside** the username and password login unless you switch that off.

Single sign-on is **off** until you set an issuer, a client ID and at least one allow rule. There is no "anyone who can sign in to the provider is an administrator" mode.

## Set it up

1. In your provider, create a **confidential web application** (authorization code flow) and add this redirect URL:

   ```
   https://tv.example.com/auth/oidc/callback
   ```

   Use the address you open the control room on. It must match exactly.
2. Copy the client ID and client secret.
3. Set the environment variables (see the table) and restart the container:

   ```yaml
   OIDC_ISSUER: https://id.example.com/realms/main
   OIDC_CLIENT_ID: kerrang-tv
   OIDC_CLIENT_SECRET: ...            # or OIDC_CLIENT_SECRET_FILE=/run/secrets/oidc
   OIDC_ALLOWED_EMAILS: you@example.com
   ```

The login page then shows a **Sign in with …** button. If something is wrong with the settings the log has a line starting `OIDC sign-in is switched off:` that names the problem.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `OIDC_ISSUER` | *(empty)* | Issuer URL. `/.well-known/openid-configuration` is read from it, and its `issuer` must match exactly. Must be `https` (plain `http` only for localhost, or with `OIDC_ALLOW_HTTP`) |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | *(empty)* | Credentials. `OIDC_CLIENT_SECRET_FILE` reads the secret from a file instead |
| `OIDC_ALLOWED_EMAILS` | *(empty)* | Comma-separated email addresses that may sign in |
| `OIDC_ALLOWED_DOMAINS` | *(empty)* | Comma-separated email domains, such as `example.com` |
| `OIDC_ALLOWED_SUBJECTS` | *(empty)* | Comma-separated provider user IDs (`sub`), the most robust rule |
| `OIDC_ALLOWED_GROUPS` | *(empty)* | Comma-separated group names; the user needs any one of them |
| `OIDC_GROUPS_CLAIM` | `groups` | Claim holding the groups (some providers use `roles`) |
| `OIDC_REQUIRE_VERIFIED_EMAIL` | `true` | Email and domain rules only match when the provider says the address is verified |
| `OIDC_ONLY` | `false` | Turn password login and first-run setup off. Ignored while SSO is not working, so you cannot lock yourself out with a typo |
| `OIDC_NAME` | `Single sign-on` | Label on the button |
| `OIDC_SCOPES` | `openid profile email` | Add `groups` if your provider needs it asked for |
| `OIDC_REDIRECT_URL` | *(derived)* | Override the callback address. By default `AUDIENCE_PUBLIC_URL` / `PUBLIC_URL` or the address you browsed to is used |
| `OIDC_CLIENT_AUTH` | `auto` | How the secret is sent to the token endpoint: `basic` (header), `post` (form body) or `auto` (basic only if the provider advertises it, otherwise post). If the log says `Client id or secret not provided`, set `post` |
| `OIDC_ALLOW_HTTP` | `false` | Permit a plain-`http` issuer on a private network |

A person is allowed if **any** rule matches. Matching is case-insensitive.

## What it checks

- Authorization code flow with **PKCE (S256)**, a random `state` and a `nonce`, held in a short-lived (10 minute), signed, `HttpOnly` cookie.
- The ID token's signature against the provider's published keys (RS/PS/ES algorithms only, never `none` or HMAC), plus issuer, audience, expiry, issued-at, subject and nonce.
- The discovery document must name the issuer you configured.
- Email, groups and subject are read from the ID token, falling back to the provider's userinfo endpoint.
- Sign-in attempts are throttled per network address.

## Accounts

The first sign-in creates an account named `oidc:<email>` (or the username or ID the provider gives). It is tied to the provider's `sub`, so it stays the same account if the email changes. These accounts have **no password**: they cannot use password login or the Password button. Remove one with `python -m app.admin delete-user` if someone leaves.

Local accounts keep working next to SSO until you set `OIDC_ONLY=true`. If you do lock yourself out, unset it, restart and use `python -m app.admin reset-password`.

## Provider notes

| Provider | Issuer |
|---|---|
| Keycloak | `https://host/realms/<realm>` |
| Authentik | `https://host/application/o/<slug>/` |
| Google | `https://accounts.google.com` (use an email or domain rule; there are no groups) |
| Microsoft Entra ID | `https://login.microsoftonline.com/<tenant-id>/v2.0` (Entra's `email` is often unverified: use `OIDC_ALLOWED_SUBJECTS`, or set `OIDC_REQUIRE_VERIFIED_EMAIL=false` knowing the risk) |
| Okta / Auth0 | `https://<tenant>.okta.com` / `https://<tenant>.auth0.com/` |

## Troubleshooting

| Problem | Check |
|---|---|
| No button on the login page | The log's `OIDC sign-in is switched off:` line. Usually a missing client ID or allow rule |
| Provider says "redirect URI mismatch" | Register exactly `https://<your address>/auth/oidc/callback`, or set `OIDC_REDIRECT_URL` (behind a proxy the app may see the wrong address) |
| "This account is not allowed" | None of the allow rules matched. The log says which claims arrived. Is the email verified? |
| "Your sign-in attempt expired" | Slow login (over 10 minutes), cookies blocked, or the callback opened in a different browser |
| "The identity … was not valid" | Wrong client ID (audience), wrong issuer, or the clock is more than a minute off |

## Notes

After the callback the page shows "Signing you in…" and moves on with a meta refresh instead of an HTTP redirect. The session cookie is `SameSite=Strict`, and browsers do not send such a cookie on the request that follows a redirect from another site.
