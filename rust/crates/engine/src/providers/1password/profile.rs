mod executable;
pub(super) const PROFILE: super::Profile = super::Profile {
    fields: &["token_env"],
    python_auth: |_| {
        executable::find()
            .is_none()
            .then_some("native 1Password requires the op CLI")
    },
};
