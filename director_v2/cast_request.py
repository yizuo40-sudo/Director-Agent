"""Source-grounded cast contracts; display/file names are never identity keys."""
import hashlib
import json
import re
import unicodedata

HEADING = re.compile(r'(?m)^\s*#{2,5}\s*(?:\*\*)?\d+[.、．]\s*([^\n()（）—：:]{1,25}?)\s*(?:[（(]([A-Za-z][A-Za-z .-]{1,45})[)）])?\s*(?:\*\*)?\s*$')


def independent_cast_request(message):
    if not (re.search(r'角色|人物|主角', message) or re.fullmatch(r'[好嗯那行可以，,\s]*(?:请|开始)?出图[吧啊了。！!\s]*', message)):
        return False
    if re.search(r'提示词|prompt|教程', message, re.I) and not re.search(r'生成|出图', message):
        return False
    text = re.sub(r'(?:不要|不得|禁止|不能|别|不需要|避免)[^，。；\n]{0,35}(?:合照|拼图|同框|海报|拼在|混在)[^，。；\n]*', '', message)
    if re.search(r'每[个位名张]|每位|单独|独立|逐个', text):
        return True
    return not bool(re.search(r'合照|拼图|同框|海报', text))


def collective_cast_request(message):
    return independent_cast_request(message) and bool(re.search(r'所有|全部|全套|一套|其余|剩余|这些|每[个位名]|单独|逐个|补齐|[二两三四五六七八2-8]\s*[个位名]', message))


def role_record(name, brief, alias=''):
    name = name.strip('* \t')
    key = 'cast_' + hashlib.sha256(name.casefold().encode('utf8')).hexdigest()[:12]
    return {'character_id': key, 'name': name, 'alias': alias.strip() or key.upper(), 'brief': brief}


def select_roles(message, roster):
    explicit = [r for r in roster if r['name'] in message or r['alias'].casefold() in message.casefold()]
    return explicit if explicit and not re.search(r'这些|全部|所有|全套|一套|其余|剩余', message) else roster


def requested_cast(message, history):
    if not independent_cast_request(message):
        return []
    for item in reversed(history):
        text = item.get('content')
        if item.get('role') != 'assistant' or not isinstance(text, str):
            continue
        matches = list(HEADING.finditer(text))
        if len(matches) < 2:
            inline = re.search(r'(?:核心|主要)角色[：:]\s*([^\n。]+)', text)
            if inline:
                names = [n.strip() for n in re.split(r'[、，,]', inline[1])]
                if 2 <= len(names) <= 8 and all(re.fullmatch(r'[\u3400-\u9fffA-Za-z .-]{1,25}', n) for n in names):
                    return select_roles(message, [role_record(n, '角色：' + n) for n in names])
            continue
        roster = []
        for i, match in enumerate(matches):
            name = match.group(1).strip('* ')
            if re.search(r'镜头|场景|步骤|方案|设定|总结|建议|提示|风格|构图|市场', name):
                continue
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            brief = re.split(r'(?m)^###\s+(?:💡|导演使用|下一步)', text[match.start():end])[0]
            if not match.group(2) and not re.search(r'角色|人物|主角|年龄|外貌|发型|服装', brief):
                continue
            roster.append(role_record(name, brief, match.group(2) or ''))
        if len(roster) >= 2:
            return select_roles(message, roster)
    return []


def extract_cast(kernel, session_id, message, history, task_id):
    """Resolve prose/Chinese scripts once, with verbatim evidence for every role."""
    turns = [x['content'] for x in history if x.get('role') == 'assistant'
             and isinstance(x.get('content'), str) and x['content'].strip()]
    source = '\n\n'.join(turns[-2:])
    if not source or len(source) > 48000:
        raise ValueError('角色原设定为空或超出完整读取范围，不能默认只生成一张')
    prompt = ('从以下最近的已讨论剧本提取本次请求涉及的完整角色名单。只做结构化提取，不生成图片。'
              '以最新故事为准，不合并已放弃的故事；包括有独立动作/台词的配角，不把路人群体当主角。'
              '如果最近已细化到分集分镜，角色名单以该分镜实际出场的人为准，前文用于补充人设；'
              '不要把早期大纲泛称且当前分镜没有出场的助理、客户、同事额外当主角，除非请求明确跨全部集数。'
              '中文名无需英文别名。未命名的主管等使用原角色称呼，不编造姓名。'
              '每项返回 name、brief（仅该人的身份/外貌/服装/性格，不能把另一角色写进来）、'
              'source_quote（原文逐字引文，必须含name）。'
              '返回JSON {"characters":[...]}，不输出其他文字。\n请求：' + message + '\n原文：\n' + source)
    system = '你提取原文角色名单，只返回JSON。不得省略角色或虚构原文引文。'
    if hasattr(kernel, 'director_turn'):
        reply = kernel.director_turn(session_id, [{'role': 'user', 'content': prompt}],
                                     system, [], json_mode=True)
        raw = reply.get('content') or ''
    else:
        raw = kernel.complete(session_id, prompt, system=system)
    value = json.loads(re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip(), flags=re.I))
    people = value.get('characters', []) if isinstance(value, dict) else []
    if not isinstance(people, list) or not 1 <= len(people) <= 8:
        raise ValueError('未得到完整可验证的角色清单，不提交单张替代全套')
    roster = []
    for person in people:
        if not isinstance(person, dict):
            raise ValueError('角色结构无效')
        name, brief, quote = (person.get(k) for k in ('name', 'brief', 'source_quote'))
        if not all(isinstance(x, str) and x.strip() for x in (name, brief, quote)) or len(name) > 40 or normalized_quote(quote) not in normalized_quote(source) or name not in quote:
            raise ValueError('角色缺少原文证据，不使用臆造名单生成')
        roster.append({**role_record(name, brief), 'source_quote': quote})
    if len({r['character_id'] for r in roster}) != len(roster):
        raise ValueError('角色清单含重复身份')
    roster = select_roles(message, roster)
    direct = re.search(r'([二两三四五六七八2-8])\s*[个位名]\s*(?:主要|核心)?(?:角色|主角|人物)', message)
    if direct:
        n = {'二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8}.get(direct[1], int(direct[1]) if direct[1].isdigit() else 0)
        if len(roster) != n:
            raise ValueError(f'要求{n}位角色，原文提取仅{len(roster)}位，不能少交付')
    return roster


def normalized_quote(text):
    # Typography-only normalization: no paraphrase or invented evidence accepted.
    text = unicodedata.normalize('NFKC', text).translate(str.maketrans({'“': '"', '”': '"', '‘': "'", '’': "'"}))
    return re.sub(r'[\s*_]', '', text)


def pending_cast(roster):
    return [r for r in roster if not r.get('existing_asset')]


def validate_cast_prompts(roster, args):
    roster = pending_cast(roster)
    prompts = args.get('prompts') or ([args['prompt']] if args.get('prompt') else [])
    if len(prompts) != len(roster):
        raise ValueError('角色清单与独立图片数量不符，不能把多人拼图当成全套角色卡')
    for index, (role, prompt) in enumerate(zip(roster, prompts)):
        if not isinstance(prompt, str) or role['alias'].casefold() not in prompt.casefold():
            raise ValueError(f"第{index+1}张缺少对应角色 {role['name']} 的身份标记 {role['alias']}")
        if any(other['alias'].casefold() in prompt.casefold() or other['name'] in prompt for other in roster if other is not role):
            raise ValueError('一张角色卡混入其他主角，须每位角色独立生成')
        if re.search(r'--(?:ar|v|cref|cw)\b|/imagine', prompt, re.I):
            raise ValueError('本机Qwen图片工具不使用Midjourney命令参数')
