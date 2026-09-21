"""
Runs on every deploy (see .github/workflows/deploy.yml): makes sure all DynamoDB tables exist.

The Platform Admin account is no longer seeded here with a default password. To create it or
change its password, run on the server:

    ./venv/bin/python manage.py set_platform_admin_password
"""
import os
import django
import logging

logging.basicConfig(
    filename='fix_prod_log.txt',
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

logging.info("Starting fix_prod_db.py script...")

try:
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'lurnexa_hrms.settings')
    django.setup()

    from core.dynamodb_service import initialize_dynamodb_tables

    logging.info("Initializing DynamoDB tables on live environment...")
    initialize_dynamodb_tables()
    logging.info("DynamoDB tables check completed.")
except Exception as e:
    logging.exception(f"Error executing fix_prod_db.py: {e}")
