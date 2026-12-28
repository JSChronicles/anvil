pub(super) const PROFILE: super::Profile = super::Profile {
    fields: &["api_token_env", "api_key_env", "api_email_env", "base_url"],
    python_auth: |_| None,
};
