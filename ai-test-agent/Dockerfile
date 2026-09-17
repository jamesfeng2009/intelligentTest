# AI 测试智能体平台 — 生产镜像
# 构建（在 ai-test-agent/ 目录下）：docker build -t intelligent-test .
FROM python:3.12-slim

WORKDIR /app

# 先装依赖（利用镜像层缓存）
# 注：requirements.txt 中的 python-docx / pdfminer.six 均为纯 Python 包，
# 无需 apt 安装 libxml2/poppler 等系统级依赖，python:3.12-slim 即可运行 PDF/Word 抽取。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码（data/ 运行时通过 PVC 挂载，不入镜像）
COPY . .

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

EXPOSE 8000

# FastAPI 入口：REST API + 静态托管（frontend/），启动时自动 init_db + 后台 worker
CMD ["python", "-m", "uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"]
