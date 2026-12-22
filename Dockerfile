# ============================================================
# 延吉文旅智能导游 Agent —— 模块6：Docker 优化（多阶段构建 + slim 瘦身）
# 阶段1 builder：用 --user 把依赖装到 /root/.local，不进入最终镜像
# 阶段2 runtime：只拷贝 /root/.local 与项目代码，基础镜像用 slim
# 说明：
#   - 依赖清单见 requirements.txt（由 requestment.txt 补全而来）
#   - 模型权重 / 向量库 / 知识库通过 docker-compose 的 volume 挂载，不打进镜像
#   - 前端入口 web_ui.py 位于项目根目录（旧版误写 core/web_ui.py 会找不到）
# ============================================================

# ---------- 阶段 1：构建依赖 ----------
FROM python:3.10-slim AS builder
WORKDIR /app

# pip 不写缓存、不检查新版本，构建更干净；使用清华源加速
# apt 也切换到清华镜像，避免容器内访问 deb.debian.org 超时/解析失败
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    PIP_EXTRA_INDEX_URL=https://download.pytorch.org/whl/cpu

# 先只拷贝依赖清单，充分利用 Docker 层缓存：改代码不会重新安装依赖
COPY requirements.txt .

# 先替换 Debian 软件源，再安装编译兜底工具；当前主链路依赖均优先使用 wheel，
# 若后续确需源码编译，可再把 build-essential 加回这里。
RUN sed -i 's|http://deb.debian.org/debian|https://mirrors.tuna.tsinghua.edu.cn/debian|g; s|http://deb.debian.org/debian-security|https://mirrors.tuna.tsinghua.edu.cn/debian-security|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --user --index-url https://pypi.tuna.tsinghua.edu.cn/simple --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt

# ---------- 阶段 2：运行镜像（瘦身） ----------
FROM python:3.10-slim AS runtime
WORKDIR /app

# 运行时环境变量
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    HF_ENDPOINT=https://hf-mirror.com \
    HF_HOME=/root/.cache/huggingface \
    PATH=/root/.local/bin:$PATH \
    PYTHONPATH=/root/.local/lib/python3.10/site-packages

# libgomp1：torch / numpy 运行所需；curl：容器健康检查
RUN sed -i 's|http://deb.debian.org/debian|https://mirrors.tuna.tsinghua.edu.cn/debian|g; s|http://deb.debian.org/debian-security|https://mirrors.tuna.tsinghua.edu.cn/debian-security|g' /etc/apt/sources.list.d/debian.sources 2>/dev/null || true \
    && apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*

# 只从 builder 拷贝已安装的 Python 包（--user 安装目录），不带编译工具链
COPY --from=builder /root/.local /root/.local

# #P1 生产可选项单独一层：PG checkpoint / psycopg / redis
# 放在主依赖之后是为了"只改这一层时不触发上面整层重装"（torch 等重装代价极高）。
# 默认运行路径不需要这些包；未设置 CHECKPOINTER_BACKEND 时程序不会 import 它们。
COPY requirements.prod.txt ./
RUN pip install --no-cache-dir --index-url https://pypi.tuna.tsinghua.edu.cn/simple \
        -r requirements.prod.txt

# 拷贝项目代码（.dockerignore 已排除 .venv、大模型库、备份目录、eval、.env 等）
COPY . .

# Streamlit 前端端口
EXPOSE 8501

# 默认启动前端；后端 FastAPI 由 docker-compose 的 api 服务用 command 覆盖启动
CMD ["streamlit", "run", "web_ui.py", "--server.address", "0.0.0.0", "--server.port", "8501", "--server.headless", "true"]
