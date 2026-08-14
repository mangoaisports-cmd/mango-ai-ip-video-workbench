# Security Policy

## Supported Releases

Security fixes target the latest published source release and the default branch
of the sanitized public repository.

## Reporting A Vulnerability

Do not open a public issue containing credentials, cookies, private media,
identity data, or account information. Use the repository's private security
advisory workflow and provide a minimal reproduction with synthetic data.

Include the affected release, the component, the expected boundary, and the
smallest safe reproduction. Maintainers will acknowledge the report privately,
coordinate a fix, and publish disclosure notes after remediation when
appropriate.

## Operational Boundaries

- Provider keys and account sessions must remain outside the repository.
- Digital-human and voice assets require documented authorization.
- Platform publication remains disabled until a local operator explicitly opts
  in and confirms each selected platform.
