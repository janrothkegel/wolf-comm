## Library to handle Wolf SmartSet communication.

### Features:
- Built-in authentication
- Session creation
- Fetch all devices you have
- Fetch all parameters description
- Fetch value for specific parameter

### Authentication errors

Network failures during authentication propagate unchanged, allowing callers to
retry transient connection errors and timeouts. This also applies to injected
HTTP clients. The library does not automatically retry authentication.

`InvalidAuth` is raised when login returns no authorization code or the token
response rejects authentication. `PortalUnavailable` (a
subclass of `InvalidAuth`) indicates a login page without a usable verification
token. Other unexpected errors propagate unchanged instead of being wrapped as
`InvalidAuth`.

After an `InvalidAuth` (including `PortalUnavailable`), a `WolfClient` waits
at least five minutes before allowing another login. Consecutive failures
double this delay up to one hour. Calls that need a login during this time
raise `FetchFailed` immediately. Calls that can use the existing session
continue normally. A successful login and session creation reset the delay.
Reuse the same client across polls to retain this protection.

### Parameter descriptions
Parameters verified only for FGB-28 system.
Other should work.
Keep in mind that core implementation of fetching parameters is removing duplications by value_id and name.
