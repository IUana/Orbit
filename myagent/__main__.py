import sys

if __name__ == "__main__":
    if sys.argv[1:] == ["gateway"]:       # 后台常驻：先起守护进程，它再拉起真正的网关（D97）
        from .pa.supervise import main
    else:
        from .cli import main
    sys.exit(main())
