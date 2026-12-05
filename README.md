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

### Parameter descriptions
Parameters verified only for FGB-28 system.
Other should work.
Keep in mind that core implementation of fetching parameters is removing duplications by value_id and name.
