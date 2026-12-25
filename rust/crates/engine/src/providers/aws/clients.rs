use std::any::{Any, TypeId};
use std::cell::RefCell;
use std::collections::HashMap;

use super::{Region, RegionalSession, SdkConfig};

/// Each session has one credential provider. Only standard SDK constructors
/// belong here, never clients with task-specific interceptors or credentials.
#[derive(Default)]
pub(super) struct Clients {
    entries: RefCell<HashMap<(TypeId, Region), Box<dyn Any>>>,
}

impl RegionalSession {
    pub(super) fn client<C: Clone + 'static>(&self, new: fn(&SdkConfig) -> C) -> C {
        self.client_in(
            self.config
                .region()
                .expect("open_region sets the region")
                .as_ref(),
            new,
        )
    }

    pub(super) fn client_in<C: Clone + 'static>(
        &self,
        region: &str,
        new: fn(&SdkConfig) -> C,
    ) -> C {
        let region = Region::new(region.to_owned());
        let mut entries = self.clients.entries.borrow_mut();
        let client = entries
            .entry((TypeId::of::<C>(), region))
            .or_insert_with_key(|(_, region)| {
                if self.config.region() == Some(region) {
                    Box::new(new(&self.config))
                } else {
                    let config = self
                        .config
                        .clone()
                        .into_builder()
                        .region(region.clone())
                        .build();
                    Box::new(new(&config))
                }
            });
        // AWS clients are cheap, shared handles. No cache borrow crosses an await.
        client
            .downcast_ref::<C>()
            .expect("keyed by client type")
            .clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::aws::AwsRuntime;
    use std::rc::Rc;

    fn runtime() -> AwsRuntime {
        AwsRuntime {
            config: SdkConfig::builder().build(),
            trail_snapshot: Default::default(),
        }
    }

    fn client(config: &SdkConfig) -> Rc<Region> {
        Rc::new(config.region().unwrap().clone())
    }

    #[test]
    fn reuse_is_limited_to_the_same_session_service_and_effective_region() {
        let account = runtime();
        let session = account.open_region("us-east-1");
        let first = session.client(client);
        assert!(Rc::ptr_eq(&first, &session.client_in("us-east-1", client)));
        let west = session.client_in("us-west-2", client);
        assert_eq!(west.as_ref().as_ref(), "us-west-2");
        assert!(Rc::ptr_eq(&west, &session.client_in("us-west-2", client)));
        assert!(!Rc::ptr_eq(
            &first,
            &runtime().open_region("us-east-1").client(client)
        ));
        assert!(!Rc::ptr_eq(
            &west,
            &account.open_region("us-west-2").client(client)
        ));
        session.client(|_| Rc::new(42));
        assert_eq!(session.clients.entries.borrow().len(), 3);
    }
}
