import logging
import os

import uvicorn

from .app import create_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("SH_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(), host=os.environ.get("SH_HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")),
                proxy_headers=False, server_header=False, access_log=False)


if __name__ == "__main__":
    main()
