import time
from datetime import datetime

print("EthioDeploy test worker started", flush=True)

while True:
    print(f"Worker is alive: {datetime.now().isoformat()}", flush=True)
    time.sleep(60)
