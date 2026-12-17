# One container image for every Lambda in the stack. SAM overrides CMD per function:
#   ApiFunction    -> seating.lambda_api.handler   (FastAPI behind API Gateway, via Mangum)
#   WorkerFunction -> seating.worker.handler       (Step Functions tasks: validate / solve / explain)
# A container image is used because OR-Tools plus its dependencies don't fit a 250 MB zip package.
FROM public.ecr.aws/lambda/python:3.13

COPY requirements-lambda.txt ${LAMBDA_TASK_ROOT}/requirements-lambda.txt
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements-lambda.txt

COPY backend/seating ${LAMBDA_TASK_ROOT}/seating

CMD ["seating.lambda_api.handler"]
