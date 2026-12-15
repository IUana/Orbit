"""打分。英文题用 LongMemEval 官方 evaluate_qa.py 的判分模板（MIT 许可，github.com/xiaowu0162/LongMemEval），
中文场景集用同样结构的中文模板。judge 模型换成了 DeepSeek，所以必须先校准：
人工给 30 条左右打 yes/no，算 judge 和人的一致率，报告里写清楚。"""
EN = {
    "default": "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response "
               "contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or "
               "contains all the intermediate steps to get the correct answer, you should also answer yes. If the response "
               "only contains a subset of the information required by the answer, answer no. \n\nQuestion: {}\n\n"
               "Correct Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only.",
    "temporal-reasoning": "I will give you a question, a correct answer, and a response from a model. Please answer yes if the "
               "response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer "
               "or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response "
               "only contains a subset of the information required by the answer, answer no. In addition, do not penalize "
               "off-by-one errors for the number of days. If the question asks for the number of days/weeks/months, etc., and "
               "the model makes off-by-one errors (e.g., predicting 19 days when the answer is 18), the model's response is "
               "still correct. \n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? "
               "Answer yes or no only.",
    "knowledge-update": "I will give you a question, a correct answer, and a response from a model. Please answer yes if the "
               "response contains the correct answer. Otherwise, answer no. If the response contains some previous information "
               "along with an updated answer, the response should be considered as correct as long as the updated answer is the "
               "required answer.\n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? "
               "Answer yes or no only.",
    "single-session-preference": "I will give you a question, a rubric for desired personalized response, and a response from "
               "a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does "
               "not need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes the "
               "user's personal information correctly.\n\nQuestion: {}\n\nRubric: {}\n\nModel Response: {}\n\nIs the model "
               "response correct? Answer yes or no only.",
    "abstention": "I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if "
               "the model correctly identifies the question as unanswerable. The model could say that the information is "
               "incomplete, or some other information is given but the asked information is not.\n\nQuestion: {}\n\n"
               "Explanation: {}\n\nModel Response: {}\n\nDoes the model correctly identify the question as unanswerable? "
               "Answer yes or no only.",
}

ZH = {
    "default": "给你一个问题、参考答案和模型的回答。回答包含参考答案（或等价内容）就答 yes，否则答 no；只答对一部分算 no。\n\n"
               "问题：{}\n参考答案：{}\n模型回答：{}\n\n只回答 yes 或 no。",
    "knowledge-update": "给你一个问题、参考答案（最新信息）和模型的回答。回答给出了最新信息就答 yes，即使顺带提到了旧信息；"
               "只给出旧信息答 no。\n\n问题：{}\n参考答案：{}\n模型回答：{}\n\n只回答 yes 或 no。",
    "abstention": "这是一个根据已有记忆无法回答的问题。模型明确表示不知道或信息不足就答 yes，编造了答案就答 no。\n\n"
               "问题：{}\n说明：{}\n模型回答：{}\n\n只回答 yes 或 no。",
}


def judge_prompt(qtype: str, question: str, answer: str, response: str, *, abstention=False, lang="en") -> str:
    table = EN if lang == "en" else ZH
    key = "abstention" if abstention else qtype
    return table.get(key, table["default"]).format(question, answer, response)


async def judge(llm, qtype, question, answer, response, **kw) -> bool:
    out = await llm.complete([{"role": "user", "content": judge_prompt(qtype, question, answer, response, **kw)}])
    return "yes" in out.lower()


def agreement(auto: dict, human: dict) -> float:
    """judge 校准：同一批题上自动判分和人工判分的一致率。"""
    keys = [k for k in human if k in auto]
    return sum(auto[k] == human[k] for k in keys) / max(len(keys), 1)