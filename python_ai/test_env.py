import os
from dotenv import load_dotenv, find_dotenv

env_path = find_dotenv()
print("DEBUG: .env path =", env_path)

load_dotenv(env_path)

print("OPENAI_API_KEY =", os.getenv("OPENAI_API_KEY"))
print("EMAIL_USER =", os.getenv("marketing@dexterousaluminiumprofile.com"))
print("EMAIL_PASS =", os.getenv("EMAIL_PASS"))
