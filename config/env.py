import os

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # Keep the offline/unit-test path dependency-free.
    def load_dotenv():
        return False

load_dotenv()

def get_mongo_uri():
    return os.getenv("MONGO_URI")

def get_mongo_db_name():
    return os.getenv("MONGO_DB_NAME", "default_db")


def get_ai_provider_name():
    return os.getenv("AI_PROVIDER", "deterministic").strip().lower()


def get_ai_base_url():
    return os.getenv("AI_BASE_URL")


def get_ai_model():
    return os.getenv("AI_MODEL")


def get_ai_api_key():
    return os.getenv("AI_API_KEY")


def get_ai_timeout_seconds():
    raw = os.getenv("AI_TIMEOUT_SECONDS", "60")
    try:
        return float(raw)
    except (TypeError, ValueError) as error:
        raise ValueError("AI_TIMEOUT_SECONDS must be numeric") from error
