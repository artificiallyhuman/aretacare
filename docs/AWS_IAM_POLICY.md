# AWS IAM Policy for AretaCare

## One IAM user per environment

Give every environment (production, staging, each developer's machine) its **own IAM user and access key**, limited to that environment's `S3_KEY_PREFIX` in the bucket (`prod/`, `staging/`, `dev/`). Never share a key across environments: a key that can reach the whole bucket lets a staging server or a laptop read and delete production health data.

The policy below allows exactly what the app does: listing, reading, writing and deleting objects under one prefix. Replace `YOUR-BUCKET-NAME` and `ENV-PREFIX` (e.g. `prod`, with no slash) in all three places:

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "ListOwnPrefixOnly",
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": "arn:aws:s3:::YOUR-BUCKET-NAME",
            "Condition": {"StringLike": {"s3:prefix": ["ENV-PREFIX/*"]}}
        },
        {
            "Sid": "ObjectsUnderOwnPrefix",
            "Effect": "Allow",
            "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"],
            "Resource": "arn:aws:s3:::YOUR-BUCKET-NAME/ENV-PREFIX/*"
        }
    ]
}
```

`S3_KEY_PREFIX` must then be set (`ENV-PREFIX/`, with the slash) in that environment: every key the app writes starts with it, and its health checks list only under it (`S3Service.check_access`). If an environment has its own bucket instead, drop the `Condition`, and use `arn:aws:s3:::YOUR-BUCKET-NAME/*` as the object resource.

## Setup Steps

For each environment:

1. **Create the policy**: IAM Console → Policies → Create policy → JSON → paste the policy above, with this environment's prefix. Name it e.g. `AretaCareS3-prod`.
2. **Create the user**: IAM Console → Users → Create user, e.g. `aretacare-prod`, no console access. Attach only that policy.
3. **Create the key**: the user → Security credentials → Create access key → "Application running outside AWS". **Save the Access Key ID and Secret Access Key immediately** (the secret is shown once), and put them only in that environment's settings.

## Environment Variables

Add to `backend/.env` (or the host's environment settings):
```env
AWS_ACCESS_KEY_ID=AKIA...your-access-key
AWS_SECRET_ACCESS_KEY=your-secret-access-key
AWS_REGION=us-east-1
S3_BUCKET_NAME=your-bucket-name
S3_KEY_PREFIX=dev/
```

## Permission Reference

| Permission | Purpose |
|------------|---------|
| s3:ListBucket (under the prefix only) | Health checks; the admin console's orphaned-file scan |
| s3:GetObject | Downloads, presigned URLs, transcription jobs reading an upload |
| s3:PutObject | Uploads, including large uploads sent in parts |
| s3:DeleteObject | Deleting files, one at a time or in batches |
| s3:AbortMultipartUpload | Cancelling a large upload that failed partway, so its parts don't linger |

**Not included (intentionally):** listing outside the prefix, s3:PutObjectAcl (the app sets no ACLs), s3:DeleteBucket, s3:CreateBucket, s3:PutBucketPolicy

## Rotating a Key

1. Create a second access key on the same user (IAM allows two), put it in the environment's settings, and redeploy.
2. Check that uploads, downloads and the admin console's System Health (S3) still work.
3. Wait at least 6 hours: presigned links signed with the old key (thumbnails last 6 hours) stop working when it is deactivated.
4. Deactivate the old key, watch for `AccessDenied` errors for a day, then delete it.

## Bucket Settings

Set these in the S3 console as an AWS admin (the app's IAM user deliberately can't change bucket policy):

- **Block public access**: all four settings on. Leave **Object Ownership** as it is.
- **Default encryption**: SSE-S3 (AES-256). The app also sets `ServerSideEncryption: AES256` on every upload. **Don't switch to SSE-KMS**: presigned downloads would then need `kms:Decrypt`, which the policy above doesn't grant, so documents, thumbnails and audio would stop opening.
- **Bucket policy: refuse anything but TLS 1.2+.** The backend (boto3) and the presigned URLs already use HTTPS, so this refuses nothing legitimate. Add these statements to the bucket policy (or to its `Statement` array if it has one):

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Sid": "DenyInsecureTransport",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": ["arn:aws:s3:::YOUR-BUCKET-NAME", "arn:aws:s3:::YOUR-BUCKET-NAME/*"],
            "Condition": {"Bool": {"aws:SecureTransport": "false"}}
        },
        {
            "Sid": "DenyOldTLS",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": ["arn:aws:s3:::YOUR-BUCKET-NAME", "arn:aws:s3:::YOUR-BUCKET-NAME/*"],
            "Condition": {"NumericLessThan": {"s3:TlsVersion": "1.2"}}
        }
    ]
}
```

After adding it, upload a document, open it, and play an audio recording. If anything is refused, delete the two statements.

## Quick Test (AWS CLI)

With the environment's own credentials (`aws configure --profile aretacare-dev`):

```bash
aws s3 ls s3://YOUR-BUCKET-NAME/dev/ --profile aretacare-dev            # works
aws s3 cp test.txt s3://YOUR-BUCKET-NAME/dev/test.txt --profile aretacare-dev
aws s3 rm s3://YOUR-BUCKET-NAME/dev/test.txt --profile aretacare-dev
aws s3 ls s3://YOUR-BUCKET-NAME/prod/ --profile aretacare-dev           # must fail: AccessDenied
```

## Troubleshooting

| Error | Solution |
|-------|----------|
| Access Denied | Check the bucket name and prefix in the policy match `S3_BUCKET_NAME` and `S3_KEY_PREFIX` |
| Bucket Not Found | Verify bucket exists and region is correct |
| Invalid Access Key | Verify credentials copied correctly (no spaces) |

## Security Best Practices

- Specify exact bucket names and prefixes, never use `*`
- One IAM user and key per environment, limited to its prefix
- Rotate credentials regularly (see Rotating a Key)
- Use IAM Roles when deploying to AWS (EC2/ECS/Lambda)
