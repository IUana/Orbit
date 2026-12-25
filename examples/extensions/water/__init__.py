"""喝水记录：50 行以内的扩展示例（D83）。用法见 examples/extensions/README.md。"""
from myagent.personal.ext import Action, ToolError, empty, params

GOAL = 2000      # 每天的目标，毫升


def register(orbit):
    def key() -> str:
        return f"water:{orbit.clock.now():%Y-%m-%d}"

    def total() -> int:
        return orbit.store.kv_get(key()) or 0

    def water_today() -> str:
        return f"今天喝了 {total()} / {GOAL} 毫升。"

    def water_add(ml: int) -> str:
        if not 0 < ml <= 3000:
            raise ToolError("一次要在 1–3000 毫升之间")
        orbit.store.kv_set(key(), total() + ml)
        return f"记下 {ml} 毫升。{water_today()}"

    def evening() -> str:
        left = GOAL - total()
        return f"**💧 喝水**\n{water_today()}" + (f"还差 {left} 毫升。" if left > 0 else "达标了。")

    # 一份定义，模型能调、斜杠命令也能用。写操作在本地扩展里一律要用户确认
    orbit.action(Action("water_today", "查看用户今天喝了多少水。", water_today, command="/喝水", parse=empty, read_only=True))
    orbit.action(Action("water_add", "用户说喝了水时，记下毫升数。", water_add, params(["ml"], ml="integer"), "/喝水",
                        lambda arg: {"ml": int(arg)} if arg.isdigit() else None), space="life")
    orbit.on("evening", evening)
