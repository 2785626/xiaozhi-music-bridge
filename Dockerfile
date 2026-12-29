# 小智自定义音乐源适配器 —— Render / HF Space 通用镜像
FROM python:3.12-slim
WORKDIR /app
COPY music_src_bridge.py .
# Render 注入 PORT；HF Space 用 app_port=9123（bridge 默认读 PORT 环境变量）
ENV PORT=9123
EXPOSE 9123
CMD ["python3", "music_src_bridge.py"]
