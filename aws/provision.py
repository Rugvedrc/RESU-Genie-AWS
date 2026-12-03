"""
AWS Infrastructure Provisioner
Run ONCE before first deployment to create all required resources.

Usage:
  python aws/provision.py

What it creates:
  S3 bucket (versioned, encrypted, private)
  DynamoDB table (PAY_PER_REQUEST, 90-day TTL)
  SQS queue + DLQ (with redrive policy)
  Qdrant collection + payload index (if QDRANT_URL is set)
  Logs all ARNs for use in task definitions
"""

import os
import sys
import json
import boto3
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

REGION        = os.getenv('AWS_REGION', 'us-east-1')
S3_BUCKET     = os.getenv('S3_BUCKET_NAME', 'resu-genie-resumes')
DYNAMO_TABLE  = os.getenv('DYNAMODB_TABLE_NAME', 'resu-genie-metadata')
SQS_NAME      = os.getenv('SQS_QUEUE_NAME', 'resu-genie-jobs')
DLQ_NAME      = os.getenv('SQS_DLQ_NAME', 'resu-genie-jobs-dlq')

sess = boto3.session.Session(region_name=REGION)
account_id = sess.client('sts').get_caller_identity()['Account']


def provision_s3():
    s3 = sess.client('s3')
    print("\n[S3] Creating bucket...")
    try:
        if REGION == 'us-east-1':
            s3.create_bucket(Bucket=S3_BUCKET)
        else:
            s3.create_bucket(Bucket=S3_BUCKET, CreateBucketConfiguration={'LocationConstraint': REGION})
    except s3.exceptions.BucketAlreadyOwnedByYou:
        print(f"  Already exists: {S3_BUCKET}")

    # Encryption
    s3.put_bucket_encryption(Bucket=S3_BUCKET, ServerSideEncryptionConfiguration={
        'Rules': [{'ApplyServerSideEncryptionByDefault': {'SSEAlgorithm': 'AES256'}}]
    })
    # Versioning
    s3.put_bucket_versioning(Bucket=S3_BUCKET, VersioningConfiguration={'Status': 'Enabled'})
    # Block ALL public access
    s3.put_public_access_block(Bucket=S3_BUCKET, PublicAccessBlockConfiguration={
        'BlockPublicAcls': True, 'IgnorePublicAcls': True,
        'BlockPublicPolicy': True, 'RestrictPublicBuckets': True
    })
    # Lifecycle rule: delete raw/ files after 30 days (they're processed)
    s3.put_bucket_lifecycle_configuration(Bucket=S3_BUCKET, LifecycleConfiguration={
        'Rules': [{
            'ID': 'expire-raw-uploads', 'Status': 'Enabled',
            'Filter': {'Prefix': 'raw/'},
            'Expiration': {'Days': 30}
        }]
    })
    print(f"  ✅ s3://{S3_BUCKET}")


def provision_dynamodb():
    dynamo = sess.resource('dynamodb')
    print("\n[DynamoDB] Creating table...")
    try:
        table = dynamo.create_table(
            TableName=DYNAMO_TABLE,
            KeySchema=[{'AttributeName': 'resume_id', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'resume_id', 'AttributeType': 'S'}],
            BillingMode='PAY_PER_REQUEST',
        )
        table.wait_until_exists()
        # Enable TTL
        sess.client('dynamodb').update_time_to_live(
            TableName=DYNAMO_TABLE,
            TimeToLiveSpecification={'Enabled': True, 'AttributeName': 'ttl'}
        )
        print(f"  ✅ Table: {DYNAMO_TABLE}")
    except dynamo.meta.client.exceptions.ResourceInUseException:
        print(f"  Already exists: {DYNAMO_TABLE}")


def provision_sqs():
    sqs = sess.client('sqs')
    print("\n[SQS] Creating DLQ + main queue...")

    # DLQ
    dlq = sqs.create_queue(QueueName=DLQ_NAME, Attributes={
        'MessageRetentionPeriod': str(14 * 24 * 3600)
    })
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq['QueueUrl'], AttributeNames=['QueueArn'])['Attributes']['QueueArn']

    # Main queue with redrive → DLQ after 3 failures
    main = sqs.create_queue(QueueName=SQS_NAME, Attributes={
        'VisibilityTimeout': '300',
        'MessageRetentionPeriod': str(4 * 24 * 3600),
        'RedrivePolicy': json.dumps({'deadLetterTargetArn': dlq_arn, 'maxReceiveCount': '3'})
    })
    queue_url = main['QueueUrl']
    print(f"  ✅ Queue: {queue_url}")
    print(f"  ✅ DLQ:   {dlq['QueueUrl']}")
    print(f"\n  ⭐ Add this to .env:\n  SQS_QUEUE_URL={queue_url}")
    return queue_url


def provision_qdrant():
    """Create the Qdrant collection on the server at QDRANT_URL."""
    url = os.getenv('QDRANT_URL')
    print("\n[Qdrant] Creating collection...")
    if not url:
        print("  ⚠️  QDRANT_URL not set — start Qdrant and re-run, or let the worker create it.")
        return None
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend'))
    from services.vector_service import ensure_collection_exists
    ensure_collection_exists()
    print(f"  ✅ Qdrant: {url}")
    return url


if __name__ == '__main__':
    print("=" * 55)
    print("  RESU-GENIE AWS Infrastructure Provisioner")
    print(f"  Account: {account_id} | Region: {REGION}")
    print("=" * 55)
    provision_s3()
    provision_dynamodb()
    queue_url = provision_sqs()
    qdrant_url = provision_qdrant()
    print("\n" + "=" * 55)
    print("  ✅ All AWS resources provisioned!")
    print("=" * 55)
    print(f"\n📋 Copy these into your .env:")
    print(f"  SQS_QUEUE_URL={queue_url or 'see above'}")
    print(f"  QDRANT_URL={qdrant_url or 'see above'}")
