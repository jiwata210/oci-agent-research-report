FROM python:3.12-slim

# 秘密情報はここに書かない。APIキー等は実行時に環境変数で渡す（READMEの環境変数名を参照）。
# PYTHONPATH: fdkコマンドから起動しても func.py が run_pipeline を読み込めるようにする。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/function

WORKDIR /function

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 1000 fn \
    && useradd --uid 1000 --gid fn --no-create-home fn

COPY func.py run_pipeline.py research_agent.py summarize_write_agent.py verify_agent.py oci_auth.py ./

USER fn

ENTRYPOINT ["fdk", "/function/func.py", "handler"]
