"""Test isolation: never load the developer's .env (real keys/tokens) into the test process."""

import os

os.environ["AI_REVIEW_NO_DOTENV"] = "1"
