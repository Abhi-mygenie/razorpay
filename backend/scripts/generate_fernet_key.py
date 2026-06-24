"""Generate a fresh Fernet key. Paste output into /app/backend/.env as FERNET_KEY.

Usage:
    python /app/backend/scripts/generate_fernet_key.py
"""
from cryptography.fernet import Fernet

if __name__ == "__main__":
    key = Fernet.generate_key().decode()
    print(key)
    print("\nPaste this into /app/backend/.env as:")
    print(f'FERNET_KEY="{key}"')
    print("\n⚠️  WARNING: if you rotate this key, all encrypted tokens in MongoDB become unreadable.")
    print("    Run scripts/migrate_encrypt_tokens.py to re-encrypt after rotation.")
