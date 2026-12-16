"""Operator commands: drain before redeploy (plan §15.4), status, one maintenance pass."""
import argparse
import json
from .maintenance import tick
from .settings import Settings
from .store import ACTIVE, Store, atomic


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('drain', 'undrain', 'status', 'maintenance-once'))
    action = parser.parse_args().action
    store = Store(Settings())
    if action == 'drain':
        with store.lock('admission'):
            atomic(store.root / '.drain', dict(schema_version=1, draining=True))
    elif action == 'undrain':
        with store.lock('admission'):
            (store.root / '.drain').unlink(missing_ok=True)
    elif action == 'maintenance-once':
        tick(store)
    print(json.dumps(dict(draining=store.draining(), worker_available=store.worker_available(),
                          active_jobs=sum(store._status(i) in ACTIVE for i in store.ids()),
                          running_jobs=sum(store._status(i) in ('running', 'cancelling') for i in store.ids()),
                          live_uploads=len(store.uploads()))))


if __name__ == '__main__':
    main()
