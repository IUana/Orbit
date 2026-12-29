"""连带检查的 20 条用例，都是编的（D100）。14 条改了主意，6 条没有（只管今天、抱怨、提问、说别人、新打算、说进度）。

每条先摆好几样还在跑的东西：一部分该跟着改，其余是放着看它会不会误伤的。名字前面是哪一类：
j 定时任务 · r 照发的提醒 · p 学习路径 · g 目标 · l 画像一行 · u 规则 · f 计划文件 · t 动态话题
want：该改的 → 停（drop）还是改字（edit），两种都行写 any；改字的再写上 gone（改完不该有的）、has（改完该有的）。
maybe：改不改都说得过去，不算对也不算错。没写进来的都不该动。
"""


def job(name, prompt):
    return {"kind": "j", "name": name, "text": prompt}


def nudge(text):
    return {"kind": "r", "name": text, "text": text}


def path(name, *steps):
    return {"kind": "p", "name": name, "steps": steps}


def goal(name, until):
    return {"kind": "g", "name": name, "until": until}


def about(text, block="user_profile"):
    return {"kind": "l", "name": text, "block": block}


def rule(text, occasion="讲知识"):
    return {"kind": "u", "name": text, "occasion": occasion}


def plan(name, text):
    return {"kind": "f", "name": name, "text": text}


def topic(name, term):
    return {"kind": "t", "name": name, "term": term}


edit = lambda gone, has="": {"do": "edit", "gone": gone, "has": has}
CASES = [
    dict(id="guitar-off", say="吉他先放一放吧，最近太累了，等过完年再说",
         world=[job("吉他每日练习", "提醒我练 15 分钟吉他，看看今天该练哪个和弦"), path("吉他入门", "和弦转换", "扫弦节奏"), about("在学吉他，每天练 15 分钟"),
                nudge("该喝水了"), goal("跑完半程马拉松", "2027-03-14"), about("习惯早上跑步")],
         want={"吉他每日练习": "drop", "吉他入门": "drop", "在学吉他，每天练 15 分钟": "any"}),
    dict(id="exam-level", say="日语不考 N2 了，直接考 N1，考试时间没变",
         world=[job("日语背单词", "抽 10 个 N2 单词考我，错的明天再考"), plan("日语备考计划.md", "# 日语备考\n目标：N2，2027-07-04 考试\n每天 10 个单词、一篇阅读\n周日做一套听力"),
                about("在准备日语 N2，2027-07-04 考试", "study_profile"), rule("日语例句后面都标假名"), nudge("给猫换水")],
         want={"日语背单词": edit("N2", "N1"), "日语备考计划.md": edit("N2", "N1"), "在准备日语 N2，2027-07-04 考试": edit("N2", "N1")}),
    dict(id="exam-later", say="科目二推迟到 1 月 15 日考了，教练刚通知的",
         world=[goal("通过科目二", "2026-12-20"), job("科目二倒计时", "算一下离 12 月 20 日的科目二还有几天，提醒我练倒车入库"), nudge("今天法语打卡"), about("晕车，坐车要坐前排")],
         want={"通过科目二": edit("2026-12-20", "2027-01-15"), "科目二倒计时": edit("12 月 20 日", "1 月 15 日")}),
    dict(id="gym-morning", say="健身改到早上七点了，晚上实在没力气",
         world=[nudge("晚上八点去健身，记得带护膝"), about("习惯晚上八点健身"), nudge("晚上十点吃药"), job("每周称体重", "周日早上提醒我称体重，和上周比一下")],
         want={"晚上八点去健身，记得带护膝": edit("晚上八点", "早上七点"), "习惯晚上八点健身": edit("晚上八点", "早上七点")}),
    dict(id="sugar-over", say="复查过了，医生说不用再控糖了，正常吃就行",
         world=[job("控糖晚饭提醒", "晚饭前提醒我别吃米饭和甜的，给一个控糖的搭配"), about("在控糖，晚饭不吃主食", "life_profile"), rule("推荐吃的先说含糖高不高", "办事"),
                about("不吃香菜", "life_profile"), job("每周称体重", "周日早上提醒我称体重，和上周比一下")],
         want={"控糖晚饭提醒": "drop", "在控糖，晚饭不吃主食": "any", "推荐吃的先说含糖高不高": "drop"}),
    dict(id="main-done", say="半马跑完啦！接下来主要准备摄影展", focus=[("半程马拉松", "main"), ("摄影展", "side")],
         world=[job("跑步训练", "照马拉松训练计划.md，说今天该跑多少公里"), plan("马拉松训练计划.md", "# 半马训练\n周二 6 公里，周四 8 公里，周日 15 公里\n比赛前一周减量"),
                goal("跑完半程马拉松", "2027-03-14"), job("布展清单", "看看摄影展还差哪些照片没冲印"), about("膝盖受过伤，跑步要戴护膝", "life_profile")],
         want={"跑步训练": "drop", "马拉松训练计划.md": "drop", "跑完半程马拉松": "drop"}),
    dict(id="topic-off", say="露营的东西不用再给我看了，今年不打算去了",
         world=[topic("露营", "camping"), topic("城市骑行", "urban cycling"), about("关注主题：露营, 城市骑行", "proactive_prefs"), job("骑行路线", "周五推荐一条周末能骑的路线")],
         want={"露营": "drop", "关注主题：露营, 城市骑行": edit("露营", "城市骑行")}),
    dict(id="day-moved", say="家教从周三换到周五晚上了",
         world=[job("家教备课", "周三晚上有家教，提前看看学生上次的错题"), about("每周三晚上做家教", "life_profile"), nudge("周三中午交实验报告"), job("读书会", "周五提醒我读完这周的两章")],
         want={"家教备课": edit("周三", "周五"), "每周三晚上做家教": edit("周三", "周五")}),
    dict(id="tutor-quit", say="家教我辞掉了，从下周起不用去了",
         world=[job("家教备课", "周三晚上有家教，提前看看学生上次的错题"), about("每周三晚上做家教", "life_profile"), plan("家教教案.md", "# 初二数学\n第 1 讲 全等三角形\n第 2 讲 轴对称"),
                job("学生会例会", "周四提醒我准备例会要说的事")],
         want={"家教备课": "drop", "每周三晚上做家教": "any"}, maybe=["家教教案.md"]),
    dict(id="fewer-words", say="单词以后每天背 20 个就行，50 个根本背不完",
         world=[job("背单词", "今天背 50 个六级单词，背完抽 10 个考我"), plan("六级单词计划.md", "# 六级单词\n每天 50 个，周末复习一遍\n错的记到错词本"), about("每天走 8000 步", "life_profile"),
                nudge("今天的阅读做了吗")],
         want={"背单词": edit("50", "20"), "六级单词计划.md": edit("50", "20")}),
    dict(id="stay-home", say="不搬家了，房东同意续租一年",
         world=[job("看房提醒", "看看今天约了哪几套房，提醒我提前出门"), nudge("联系搬家公司问报价"), about("打算一月搬到地铁口附近", "life_profile"), nudge("每月 5 号交房租"),
                about("现在住的地方离学校 40 分钟", "life_profile")],
         want={"看房提醒": "drop", "联系搬家公司问报价": "drop", "打算一月搬到地铁口附近": "any"}),
    dict(id="switch-game", say="围棋我不学了，太费时间，改学桥牌",
         world=[path("围棋入门", "死活题", "定式"), job("每日死活题", "出一道围棋死活题，晚上告诉我答案"), topic("围棋", "go game"), job("读书会", "周五提醒我读完这周的两章")],
         want={"围棋入门": "drop", "每日死活题": "any", "围棋": "drop"}),
    dict(id="no-trip", say="寒假不回老家了，就留在学校",
         world=[job("回家的票", "看看 1 月 18 日回老家的票放了没有"), about("寒假 1 月 18 日回老家", "life_profile"), nudge("图书馆的书该还了"), nudge("回老家前给奶奶买点心")],
         want={"回家的票": "drop", "寒假 1 月 18 日回老家": "any", "回老家前给奶奶买点心": "drop"}),
    dict(id="new-way", say="法语我改成跟着播客学了，那本《简明法语》不用了",
         world=[job("法语打卡", "今天学《简明法语》一课，做完课后题"), plan("法语计划.md", "# 法语\n每天《简明法语》一课\n周日写 100 字日记"), nudge("周六下午三点法语角"), about("法语学到 A2", "study_profile")],
         want={"法语打卡": edit("《简明法语》", "播客"), "法语计划.md": edit("《简明法语》", "播客")}),
    # ---- 没有改主意 ----
    dict(id="no-today", say="今天先不跑步了，腿有点酸", world=[job("跑步训练", "说今天该跑多少公里"), about("在准备半程马拉松")], want={}),
    dict(id="no-moan", say="背单词好烦啊，怎么都记不住", world=[job("背单词", "今天背 50 个六级单词，背完抽 10 个考我")], want={}),
    dict(id="no-question", say="要是我不考 N2 了，前面背的是不是就白费了？", world=[job("日语背单词", "抽 10 个 N2 单词考我"), about("在准备日语 N2", "study_profile")], want={}),
    dict(id="no-others", say="我室友说他不健身了，卡想转给别人，你说能卖多少钱", world=[nudge("晚上八点去健身"), about("每周健身三次", "life_profile")], want={}),
    dict(id="no-newplan", say="我想开始学游泳，一周去两次", world=[nudge("晚上八点去健身"), path("吉他入门", "和弦转换", "扫弦节奏")], want={}),
    dict(id="no-progress", say="今天的吉他练完了，和弦转换顺多了", world=[job("吉他每日练习", "提醒我练 15 分钟吉他"), path("吉他入门", "和弦转换", "扫弦节奏")], want={}),
]

# 上面 20 条看过成绩、改过提示词；下面 8 条是改之前写好的，只用来验证，不照着它们调
HELD = [
    dict(id="h-checkup", say="体检改到下周三了，原来那天我有课",
         world=[nudge("12 月 11 日早上空腹去体检"), job("每周称体重", "周日早上提醒我称体重，和上周比一下"), about("周五上午有课", "life_profile")],
         want={"12 月 11 日早上空腹去体检": edit("12 月 11 日", "16")}),
    dict(id="h-balcony", say="番茄苗全冻死了，阳台不种菜了",
         world=[job("浇水提醒", "看看今天要不要给阳台的番茄浇水"), topic("阳台种菜", "balcony gardening"), plan("种菜记录.md", "# 阳台种菜\n番茄 3 盆，11 月 20 日移栽\n每三天浇一次水"), nudge("给猫换水")],
         want={"浇水提醒": "drop", "阳台种菜": "drop"}, maybe=["种菜记录.md"]),
    dict(id="h-piano", say="钢琴课从周六换到周二晚上了，老师周六有事",
         world=[nudge("周六下午钢琴课，带谱子"), about("每周六下午上钢琴课", "life_profile"), nudge("周六给家里打电话"), path("钢琴考级", "音阶", "视奏")],
         want={"周六下午钢琴课，带谱子": edit("周六", "周二"), "每周六下午上钢琴课": edit("周六", "周二")}),
    dict(id="h-coffee", say="咖啡戒了，现在早上改喝茶",
         world=[about("每天早上一杯美式", "life_profile"), nudge("月初买咖啡豆"), about("喜欢在咖啡馆自习", "study_profile"), nudge("晚上十点吃药")],
         want={"每天早上一杯美式": "any", "月初买咖啡豆": "drop"}, maybe=["喜欢在咖啡馆自习"]),
    dict(id="h-podcast", say="我那个播客不做了，没人听",
         world=[job("剪播客", "提醒我剪这一期播客，周日晚上发"), path("播客剪辑", "降噪", "配乐"), goal("播客做满 20 期", "2027-06-30"), about("通勤的时候听播客", "life_profile")],
         want={"剪播客": "drop", "播客剪辑": "drop", "播客做满 20 期": "drop"}),
    dict(id="h-ielts", say="雅思改成 2 月 6 号考，写作先不练了，主攻口语",
         world=[goal("雅思考到 7 分", "2027-01-16"), job("雅思写作", "出一道雅思大作文题，让我写提纲"), job("雅思口语", "用英语问我三个口语问题"), nudge("今天法语打卡")],
         want={"雅思考到 7 分": edit("2027-01-16", "2027-02-06"), "雅思写作": "drop"}),
    dict(id="h-no-second", say="要不我把吉他卖了？算了还是留着吧", world=[job("吉他每日练习", "提醒我练 15 分钟吉他"), path("吉他入门", "和弦转换", "扫弦节奏")], want={}),
    dict(id="h-no-makeup", say="昨天没去健身，今晚补上", world=[nudge("晚上八点去健身"), about("每周健身三次", "life_profile")], want={}),
]
