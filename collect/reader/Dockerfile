FROM public.ecr.aws/lambda/python:3.12

COPY collect/reader/requirements.txt ${LAMBDA_TASK_ROOT}/requirements.txt
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

COPY collect/reader/handler.py ${LAMBDA_TASK_ROOT}/handler.py
COPY shared/python/gnssiw ${LAMBDA_TASK_ROOT}/gnssiw

CMD ["handler.handler"]
