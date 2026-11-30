import argparse
import json
from pathlib import Path

from .app import create_app
from .schema import RegisterRequest
from .service import Service
from .training import ReviewedWindowDataset


def main():
    parser = argparse.ArgumentParser(description="datecollect 本地机器人数据标注与训练样本工具")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="启动仅本机可访问的标注界面")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--storage", type=Path, default=Path("工作数据"))
    register = sub.add_parser("register", help="注册已解压的只读 LeRobot 数据集目录")
    register.add_argument("path", type=Path)
    register.add_argument("--name", default="")
    register.add_argument("--storage", type=Path, default=Path("工作数据"))
    check = sub.add_parser("check-manifest", help="验证清单并真实读取一个训练样本，不训练模型")
    check.add_argument("manifest", type=Path)
    check.add_argument("--split", choices=["train", "validation", "test"], default="train")
    args = parser.parse_args()
    if args.command == "serve":
        import uvicorn
        uvicorn.run(create_app(args.storage), host="127.0.0.1", port=args.port)
    elif args.command == "register":
        record = Service(args.storage).register(RegisterRequest(path=str(args.path), name=args.name))
        print(json.dumps(record, ensure_ascii=False, indent=2))
    else:
        dataset = ReviewedWindowDataset(args.manifest, args.split)
        sample = dataset[0]
        print(json.dumps({"windows": len(dataset), "first_sample": {
            key: list(value.shape) if hasattr(value, "shape") else value for key, value in sample.items()
        }}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
