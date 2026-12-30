# The site's container (deploy/Dockerfile) with what it takes to answer Lambda's events. deploy.sh builds both.
ARG SITE=ghost-bus
FROM public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 AS adapter
FROM ${SITE}
USER root
RUN pip install --no-cache-dir "boto3>=1.40"
COPY --from=adapter /lambda-adapter /opt/extensions/lambda-adapter
COPY deploy/aws/site.py /site/on_aws.py
USER rider
HEALTHCHECK NONE
CMD ["python", "on_aws.py"]
