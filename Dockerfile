# One image for all Lambda functions. Terraform sets the command of each.
ARG PYTHON=public.ecr.aws/lambda/python:3.13

FROM ${PYTHON} AS packages
COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /usr/local/bin/uv
WORKDIR /build
COPY pyproject.toml uv.lock ./
# Exactly the locked versions, checked against their hashes, and only ready-made packages: nothing is compiled.
RUN uv export --quiet --frozen --no-dev --no-emit-project --output-file requirements.txt \
    && uv pip install --quiet --require-hashes --only-binary :all: --compile-bytecode \
        --target /packages --requirements requirements.txt

FROM ${PYTHON}
COPY --from=packages /packages ${LAMBDA_TASK_ROOT}
COPY src/live_ranking ${LAMBDA_TASK_ROOT}/live_ranking
# Loading everything once makes the build fail if a function could not start.
RUN python -m compileall -q ${LAMBDA_TASK_ROOT}/live_ranking \
    && python -c "import live_ranking.aws.jobs, live_ranking.aws.web"
CMD ["live_ranking.aws.web.feed"]
