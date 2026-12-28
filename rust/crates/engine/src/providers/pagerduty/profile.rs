pub(super) const PROFILE: super::Profile = super::Profile {
    fields: &[
        "api_url",
        "auth_type",
        "from_email",
        "subdomain",
        "token_env",
    ],
    python_auth: |_| None,
};
