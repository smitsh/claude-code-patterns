"""Delete traces and claims whose deletion date has passed. Run daily.

python -m data.purge
"""

from gateway.app import build_store
from gateway.settings import Settings

if __name__ == "__main__":
    print(build_store(Settings.from_env()).purge_expired())
