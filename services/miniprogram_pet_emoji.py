"""Nine-panel pet emoji generation, using the existing image task worker."""
import json
import os
import secrets
import threading
from io import BytesIO
from pathlib import Path
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from app_config import get_qwen_config

ROOT = Path(__file__).resolve().parent
LIBRARY = json.loads((ROOT / 'pet_emoji_library.json').read_text(encoding='utf-8'))
PROMPT = (ROOT / 'pet_emoji_prompt.txt').read_text(encoding='utf-8')
MARKER = '【宠物表情九宫格】'
NEW_YEAR_LIBRARY = json.loads((ROOT / 'pet_new_year_emoji_library.json').read_text(encoding='utf-8'))
NEW_YEAR_PROMPT = (ROOT / 'pet_new_year_emoji_prompt.txt').read_text(encoding='utf-8')
NEW_YEAR_MARKER = '【宠物拜年表情九宫格】'

# These presets produce clean cutouts. The mini-program typesets captions locally.
PLAY_SCENES = {
    'voice': ('听见拆零食袋，竖耳侧目，眼睛瞪圆', '挤进小纸箱，一只爪子霸气地搭在箱边'),
    'ask': ('从原木色门框边探头，看向画面右方，眯眼等迟到的朋友',),
    'reply': ('裹在蓝色被子里刚醒，心虚地向画面左方偷瞄',),
    'taste': ('低头仔细嗅一小碟猫粮，表情专注，碟子选蓝色陶瓷', '眯眼舔嘴角，一只爪子按住已经吃空的蓝色小碟，露出心满意足的表情'),
    'picky': ('凑近一小碟猫粮，犹豫地嗅闻，碟子选蓝色陶瓷', '头扭到一边，身体背对装满粮的蓝色小碟，眼神嫌弃'),
    'decline': ('蜷在浅紫色软垫上，前爪紧紧抱住软垫，坚定地拒绝起身', '从橙色小毯里抬起一只爪子轻轻挥手，眼神友好而抱歉'),
    'feed': ('两爪推着暖黄色哑光陶瓷空饭碗，抬头可怜巴巴地讨饭', '已经吃饱，露出肚皮躺倒，嘴角粘着一粒粮'),
    'mischief': ('做坏事后心虚地偷瞄', '在闯祸现场得意地展示自己的杰作'),
}


# Each entry is a complete scene. Both panels use the same named prop.
PAIRED_SCENES = {
    'voice': {
        'snack': ('红色零食袋', [('围观', '侧身竖耳', '盯着红色零食袋'), ('开心', '眯眼欢呼', '守在红色零食袋旁')]),
        'box': ('棕色纸箱', [('疑惑', '大幅歪头', '看着棕色纸箱'), ('得意', '挺胸昂头', '坐在棕色纸箱中')]),
        'toy': ('橙色毛绒玩具', [('回应', '挥爪打招呼', '面对橙色毛绒玩具'), ('开心', '眯眼欢呼', '抱着橙色毛绒玩具')]),
        'bowl': ('蓝色饭碗', [('围观', '探头盯着主人', '守在空的蓝色饭碗旁等饭'), ('回应', '抬爪轻拍空碗', '坐在空的蓝色饭碗旁催饭')]),
    },
    'decline': {
        'cushion': ('紫色软垫', [('傲娇', '抬高下巴侧视', '坐在紫色软垫上不愿起身'), ('回应', '挥爪打招呼', '坐在紫色软垫旁友好地婉拒')]),
        'blanket': ('橙色小毯', [('疲惫', '四脚朝天躺平', '躺在橙色小毯上休息'), ('尴尬', '捂脸缩头', '裹在橙色小毯里不好意思地拒绝')]),
        'bed': ('蓝色宠物床', [('嫌弃', '单爪捂脸', '躺在蓝色宠物床上不想出门'), ('委屈', '双爪合拢可怜巴巴', '坐在蓝色宠物床旁请求谅解')]),
        'box': ('棕色纸箱', [('傲娇', '抬高下巴侧视', '坐在棕色纸箱里不肯出来'), ('回应', '挥爪打招呼', '从棕色纸箱中友好地挥爪婉拒')]),
    },
    'mischief': {
        'flowerpot': ('橙色花盆', [('尴尬', '侧眼偷看', '面对打翻的橙色花盆和散落泥土'), ('得意', '挺胸昂头', '站在打翻的橙色花盆旁')]),
        'tissue': ('白色纸巾', [('尴尬', '捂脸缩头', '面对扯乱的白色纸巾'), ('开心', '眯眼欢呼', '坐在扯乱的白色纸巾旁')]),
        'paper': ('白色纸团', [('委屈', '泪眼低头', '面对散落的白色纸团'), ('得意', '挺胸昂头', '站在散落的白色纸团旁')]),
        'pillow': ('紫色抱枕', [('尴尬', '侧眼偷看', '面对破开的紫色抱枕和散落棉絮'), ('开心', '眯眼欢呼', '坐在破开的紫色抱枕和散落棉絮旁')]),
        'yarn': ('橙色毛线球', [('尴尬', '捂脸缩头', '面对散开的橙色毛线球'), ('得意', '挺胸昂头', '坐在散开的橙色毛线球旁')]),
    },
}


# Additional paired situations, matched to familiar owner experiences.
PAIRED_SCENES['voice'].update({
    'supervise': ('灰色键盘', [('围观', '探头盯着主人', '趴在灰色键盘旁认真监工'), ('围观', '抬爪按住键盘', '守在灰色键盘旁要求陪玩')]),
    'seat': ('黄色沙发软垫', [('疑惑', '大幅歪头', '站在黄色沙发软垫旁观察'), ('得意', '挺胸昂头', '坐在黄色沙发软垫上占座')]),
    'wake': ('蓝色睡眠小毯', [('疲惫', '趴下闭眼休息', '裹在蓝色睡眠小毯里不想起床'), ('回应', '抬爪示意暂停', '裹着蓝色睡眠小毯拒绝被叫醒')]),
    'affection': ('紫色绒球玩具', [('亲昵', '向镜头伸爪', '坐在紫色绒球玩具旁望着主人'), ('亲昵', '张开前爪求抱抱', '守在紫色绒球玩具旁撒娇')]),
})
PAIRED_SCENES['decline'].update({
    'overtime': ('银色笔记本电脑', [('疲惫', '趴下闭眼休息', '趴在银色笔记本电脑旁拒绝加班'), ('嫌弃', '抬爪挡在身前', '坐在银色笔记本电脑旁挡住工作')]),
    'hurry': ('蓝色小闹钟', [('疲惫', '趴下闭眼休息', '靠着蓝色小闹钟表示需要休息'), ('回应', '抬爪示意暂停', '坐在蓝色小闹钟旁请求别催促')]),
    'invite': ('橙色邀请卡', [('疑惑', '大幅歪头', '看着橙色邀请卡礼貌回应'), ('回应', '挥爪打招呼', '在橙色邀请卡旁挥爪婉拒')]),
    'social': ('棕色遮挡纸箱', [('尴尬', '缩头躲在道具后', '躲在棕色遮挡纸箱后不想社交'), ('回应', '挥爪打招呼', '从棕色遮挡纸箱后探头友好挥爪')]),
})
PAIRED_SCENES['mischief'].update({
    'rubbish': ('橙色垃圾桶', [('尴尬', '侧眼偷看', '面对打翻的橙色垃圾桶和散落纸团'), ('得意', '挺胸昂头', '站在打翻的橙色垃圾桶与纸团旁')]),
    'snack_theft': ('打开的红色零食袋', [('尴尬', '将前爪藏在身后', '守在打开的红色零食袋旁心虚偷看'), ('得意', '把前爪搭在道具上', '靠着打开的红色零食袋和少量零食碎屑')]),
    'cup': ('倒下的蓝色空杯', [('尴尬', '缩头躲在道具后', '躲在倒下的蓝色空杯后装无辜'), ('疑惑', '大幅歪头', '面对倒下的蓝色空杯疑惑张望')]),
})


# Emotion-led paired scenes requested for the existing public plays.
PAIRED_SCENES['voice'].update({
    'aloof': ('浅紫色小靠垫', [('嫌弃', '半眯眼斜视主人', '在浅紫色小靠垫旁观察主人'), ('嫌弃', '扭头抬爪婉拒', '在浅紫色小靠垫旁拒绝互动')]),
    'foodie': ('暖黄色陶瓷饭碗', [('回应', '两爪轻推空碗', '面前是空的暖黄色陶瓷饭碗，表现催饭'), ('开心', '舔嘴角露出满足神态', '身旁是吃空的暖黄色陶瓷饭碗，表现吃饱的满足')]),
    'comfort': ('粉色毛绒玩具', [('亲昵', '轻轻靠近镜头', '在粉色毛绒玩具旁温柔安慰主人'), ('亲昵', '抱住毛绒玩具贴贴', '与粉色毛绒玩具温柔贴贴')]),
    'snore': ('浅蓝色柔软小毯', [('疲惫', '蜷起身体闭眼睡觉', '在浅蓝色柔软小毯上安静入睡'), ('疲惫', '四脚朝天熟睡', '在浅蓝色柔软小毯上睡得香甜')]),
})
PAIRED_SCENES['mischief'].update({
    'playful_mess': ('被扯乱的橙色毛绒抱枕', [('尴尬', '低头心虚地侧眼偷看', '身旁是被扯乱的橙色毛绒抱枕和少量散落棉絮，像闯祸后心虚'), ('得意', '抬爪指向闯祸现场', '在被扯乱的橙色毛绒抱枕和少量散落棉絮旁展示闯祸现场')]),
})

# Ask and reply are separate tasks on different devices. A shared scene key
# makes the prop reproducible without relying on random state across tasks.
CHAT_SCENES = {
    'door': ('原木色门框', ('围观', '侧身竖耳'), ('尴尬', '侧眼偷看')),
    'box': ('棕色纸箱', ('疑惑', '大幅歪头'), ('回应', '举爪敬礼')),
    'toy': ('橙色毛绒玩具', ('回应', '挥爪打招呼'), ('开心', '眯眼欢呼')),
    'cushion': ('紫色软垫', ('疑惑', '大幅歪头'), ('回应', '挥爪打招呼')),
}


def choose_play_scenes(play, pair_scene=None):
    if play in ('ask', 'reply'):
        prop, ask_action, reply_action = CHAT_SCENES[pair_scene or 'door']
        emotion, action = ask_action if play == 'ask' else reply_action
        direction = '右' if play == 'ask' else '左'
        entries = [(emotion, action, f'靠近{prop}，朝画面{direction}侧看')]
    elif play in PAIRED_SCENES:
        _, entries = secrets.choice(list(PAIRED_SCENES[play].values()))
    else:
        return PLAY_SCENES[play]
    scenes = []
    for emotion, action, context in entries:
        if emotion not in LIBRARY or action not in LIBRARY[emotion].get('actions', []):
            raise ValueError('玩法动作与情绪库不匹配')
        scenes.append(f'{context}；关键动作：{action}；情绪：{emotion}')
    return tuple(scenes)


# Captions are tied to the selected scenario and panel, not inferred from
# visual recognition. The client may reorder these suggestions without a call.
SCENE_CAPTIONS = {
    '红色零食袋': (['谁拆零食了','有我的份吗','交出零食','我都听见了','不带我一个？','让我尝尝'], ['零食归我','好吃就多来点','再来一口','我还没吃够','今天真幸福','让我守着']),
    '棕色纸箱': (['这是谁的箱子','让我进去看看','这里能坐吗','发现新地盘','这个箱子不错','借我待一会'], ['箱子归我','这是我的地盘','别跟我抢','我就待这儿','不出来了','专属座位']),
    '橙色毛绒玩具': (['这是什么玩具','陪我玩一会','让我看看','你要玩吗','发现新朋友','快来一起玩'], ['玩具归我','再玩一会嘛','一起玩吧','今天真开心','我的好朋友','不许抢玩具']),
    '蓝色饭碗': (['饭好了吗','碗怎么空了','什么时候开饭','我饿啦','快看我的碗','该吃饭啦'], ['厨房是不是忘了我','什么时候开饭','空碗需要填满','快来看看我的碗','我饿得等不及了','开饭开饭']),
    '紫色软垫': (['我不想起','今天不出门','让我再躺会','暂时不方便','我想休息','这次就算啦'], ['下次一定','让我再歇会','抱歉啦','改天再说','今天先不了','谢谢你的邀请']),
    '橙色小毯': (['让我再睡会','今天不想动','被窝太舒服','暂时离不开','我先躺会','今天先不了'], ['下次再约','我先休息啦','抱歉啦','改天一定','今天先躺平','谢谢你想到我']),
    '蓝色宠物床': (['我的床离不开我','我想再睡会','今天不出门','暂时不方便','我先休息','这次就不了'], ['下次再约','实在起不来','抱歉啦','改天一定','今天先不了','请原谅我']),
    '橙色花盆': (['花盆怎么倒了','我什么都不知道','真的不是我','它自己倒的','我只是路过','你听我解释'], ['我只是看看','它先动的手','意外纯属意外','我帮你检查过了','现场交给你了','下次还敢']),
    '白色纸巾': (['纸巾怎么乱了','我什么都没干','我只是路过','不是我弄的','你听我解释','它自己散的'], ['纸巾真好玩','我帮你拆开了','现场交给你了','意外纯属意外','我只是试试','下次还敢']),
    '白色纸团': (['纸团哪来的','我什么都不知道','不是我弄的','我只是路过','你听我解释','它自己滚的'], ['我帮你整理了','纸团真好玩','现场交给你了','意外纯属意外','我只是试试','下次还敢']),
    '紫色抱枕': (['抱枕怎么破了','不是我弄的','我只是路过','你听我解释','棉花自己出来的','我什么都不知道'], ['我帮你检查了','里面居然有棉花','现场交给你了','意外纯属意外','我只是试试','下次还敢']),
    '橙色毛线球': (['毛线怎么散了','我什么都不知道','不是我弄的','我只是路过','你听我解释','它自己散开的'], ['毛线真好玩','我帮你拆开了','现场交给你了','意外纯属意外','我只是试试','下次还敢']),
}
SCENE_CAPTIONS.update({
    "灰色键盘": [
        [
            "我在帮你监工",
            "你继续工作",
            "这个做完了吗",
            "进度怎么样",
            "我看看屏幕",
            "认真上班哦"
        ],
        [
            "先陪我",
            "工作到此为止",
            "键盘归我了",
            "轮到我出场",
            "别光顾着工作",
            "看看我嘛"
        ]
    ],
    "黄色沙发软垫": [
        [
            "这个位置空着吗",
            "我能坐这吗",
            "让我看看",
            "这个位置不错",
            "借我坐一下",
            "你坐哪儿"
        ],
        [
            "现在归我了",
            "你坐别的地方",
            "我的专属座位",
            "先来先得",
            "这地方真舒服",
            "不许跟我抢"
        ]
    ],
    "蓝色睡眠小毯": [
        [
            "再睡五分钟",
            "不要叫醒我",
            "我还没睡够",
            "让我再眯会",
            "现在几点了",
            "被窝太舒服"
        ],
        [
            "别叫我",
            "等我睡醒再说",
            "拒绝起床",
            "请保持安静",
            "我不想起",
            "晚点再营业"
        ]
    ],
    "紫色绒球玩具": [
        [
            "你忙完了吗",
            "能陪陪我吗",
            "看看我嘛",
            "我在这里等你",
            "要不要一起玩",
            "我想你啦"
        ],
        [
            "轮到我了",
            "快来抱抱我",
            "陪我玩一会",
            "我想贴贴",
            "摸摸我嘛",
            "现在抱一个"
        ]
    ],
    "银色笔记本电脑": [
        [
            "今天先到这里",
            "工作辛苦了",
            "我先休息一下",
            "今天有点累",
            "下班时间到了",
            "电脑先合上"
        ],
        [
            "它不批准加班",
            "今晚先不加班",
            "明天再继续",
            "我家有安排",
            "请先下班",
            "谢谢理解"
        ]
    ],
    "蓝色小闹钟": [
        [
            "正在努力",
            "让我缓缓",
            "时间过得好快",
            "别着急呀",
            "我需要休息",
            "容我想想"
        ],
        [
            "先别催我",
            "慢一点可以吗",
            "我会尽快的",
            "请给点时间",
            "等等再说",
            "先暂停一下"
        ]
    ],
    "橙色邀请卡": [
        [
            "谢谢你邀请",
            "收到你的邀请啦",
            "我看到啦",
            "真的很感谢",
            "心意收到了",
            "谢谢想到我"
        ],
        [
            "这次先不了",
            "下次再约",
            "改天一起呀",
            "今天不方便",
            "下次有机会",
            "祝你们玩得开心"
        ]
    ],
    "棕色遮挡纸箱": [
        [
            "今天先不营业",
            "我想安静一下",
            "今天不太方便",
            "让我躲一会",
            "先不聊天啦",
            "我需要独处"
        ],
        [
            "改天再聊",
            "谢谢你想到我",
            "下次再说",
            "今天先不了",
            "心意收到了",
            "请原谅我"
        ]
    ],
    "橙色垃圾桶": [
        [
            "垃圾桶怎么倒了",
            "不是我弄的",
            "我只是路过",
            "它自己倒的",
            "你听我解释",
            "我什么都不知道"
        ],
        [
            "我帮你检查了",
            "现场有点乱",
            "这事说来话长",
            "纸团自己跑出来",
            "只是小意外",
            "收拾一下就好"
        ]
    ],
    "打开的红色零食袋": [
        [
            "谁打开的零食",
            "我什么都没吃",
            "我只是闻了闻",
            "不是我打开的",
            "你听我解释",
            "零食自己出来的"
        ],
        [
            "嘴边是什么",
            "证据不太充分",
            "我帮你尝过了",
            "味道确实不错",
            "让我解释一下",
            "下次还敢"
        ]
    ],
    "倒下的蓝色空杯": [
        [
            "杯子怎么倒了",
            "它自己滑的",
            "我只是路过",
            "不是我碰的",
            "你听我解释",
            "我什么都不知道"
        ],
        [
            "只是做个实验",
            "杯子已经倒了",
            "现场就是这样",
            "意外纯属意外",
            "我帮你检查了",
            "可以扶起来吗"
        ]
    ]
})

SCENE_CAPTIONS.update({
    "浅紫色小靠垫": [
        [
            "你有事吗",
            "让我看看",
            "我听着呢",
            "你继续说",
            "我正在观察",
            "你先等等"
        ],
        [
            "莫挨我",
            "保持距离",
            "我不想理你",
            "你开心就好",
            "我先走一步",
            "不跟你一般见识"
        ]
    ],
    "暖黄色陶瓷饭碗": [
        [
            "饭呢饭呢",
            "什么时候开饭",
            "碗还是空的",
            "我已经等很久了",
            "厨房忘记我了吗",
            "快来看看我的碗"
        ],
        [
            "吃饱啦",
            "今天吃得真香",
            "饭后休息一下",
            "满足得眯眼",
            "干饭成功",
            "下顿什么时候"
        ]
    ],
    "粉色毛绒玩具": [
        [
            "今天辛苦啦",
            "让我陪陪你",
            "我在这里",
            "不要难过呀",
            "慢慢来就好",
            "先休息一下"
        ],
        [
            "给你充充电",
            "难过就抱抱",
            "陪在你身边",
            "把烦恼交给我",
            "抱抱就好啦",
            "我一直都在"
        ]
    ],
    "浅蓝色柔软小毯": [
        [
            "先睡一会儿",
            "晚安啦",
            "让我眯一会",
            "梦里见",
            "睡个好觉",
            "小毯真舒服"
        ],
        [
            "呼噜发动机启动",
            "呼噜声震天",
            "睡得真香",
            "我睡着了吗",
            "梦里全是零食",
            "请勿打扰美梦"
        ]
    ],
    "被扯乱的橙色毛绒抱枕": [
        [
            "不是我干的",
            "我只是路过",
            "抱枕自己破的",
            "你听我解释",
            "我什么都不知道",
            "先别生气"
        ],
        [
            "案发现场在这里",
            "它先动的手",
            "里面居然有棉花",
            "我帮你检查了",
            "现场有点乱",
            "下次还敢"
        ]
    ]
})

# Fifteen curated two-panel scenes with scene-specific dialogue.
CURATED_SCENE_LIBRARY = json.loads((ROOT / 'pet_emoji_scene_additions.json').read_text(encoding='utf-8'))
for _play, _scenes in CURATED_SCENE_LIBRARY['scenes'].items():
    PAIRED_SCENES[_play].update(_scenes)
SCENE_CAPTIONS.update(CURATED_SCENE_LIBRARY['captions'])

DECLINE_BOX_CAPTIONS = (
    ['箱子里很舒服', '我不想出来', '让我再待会', '今天先不了', '暂时不方便', '这次就算啦'],
    ['下次再约', '箱子离不开我', '抱歉啦', '改天一定', '我先待在这', '谢谢你的邀请'],
)
CHAT_CAPTIONS = (
    ['在吗在吗','你在干嘛','出来玩呀','听得到吗','有空吗','你来不来'],
    ['我在我在','这就来啦','来了来了','听得到','马上就来','一起玩吧'],
)


EXTRA_PLAY_CAPTIONS = {
    'voice': ['快看看我', '我有话说', '听我说两句', '你注意到我了吗', '让我来说', '我也想参与', '你听我讲', '这事我有看法'],
    'decline': ['这回就算啦', '让我缓缓', '我先不去了', '感谢邀请', '今天不太行', '下次有机会', '等我有空再约', '先说声抱歉'],
    'mischief': ['事情不是你想的那样', '这事说来话长', '先别急着批评', '我可以解释', '给我个机会', '咱们好好商量', '我下次注意', '先冷静一下'],
    'ask': ['你听我说', '可以问你吗', '你有时间吗', '快理理我', '有件事想问你', '能陪我吗'],
    'reply': ['我听着呢', '你尽管说', '我有时间', '这就回应你', '你说吧', '当然可以'],
}


def play_caption_suggestions(play, scenes):
    if play in ('ask', 'reply'):
        return [list(CHAT_CAPTIONS[play == 'reply']) + EXTRA_PLAY_CAPTIONS[play]]
    for prop, entries in PAIRED_SCENES.get(play, {}).values():
        if len(entries) == len(scenes) and all(context in scene for (_, _, context), scene in zip(entries, scenes)):
            groups = DECLINE_BOX_CAPTIONS if play == 'decline' and prop == '棕色纸箱' else SCENE_CAPTIONS[prop]
            return [list(dict.fromkeys(list(options) + EXTRA_PLAY_CAPTIONS[play])) for options in groups]
    return [[] for _ in scenes]


def play_prompt(scenes):
    layout = ('画一张居中单宠特写。' if len(scenes) == 1 else
              '正方形画布左右严格等分两格，左一格右一格，各自包含一只完整宠物和道具，彼此不接触。')
    return ('以参考照片为唯一宠物外貌依据，保持物种、毛色和花纹，真实毛发、夸张神态。'
            + layout + '场景依次为：' + '；'.join(scenes)
            + '。用于绿幕抠图。全画布使用均匀明亮的纯绿色背景（RGB 0,255,0），不要阴影、渐变、地板或墙面。'
            '宠物的天然毛色不变，仅画本格动作提到的道具，道具状态按描述呈现、非绿色，主体及道具四周留足绿幕。'
            '每格以指定的一个关键动作为视觉重点，结合情绪和道具自然演绎。眼神、耳朵、嘴部和其他肢体可自由变化，保持自然、生动；'
            '保证关键动作和道具清晰可辨、五官不被遮挡，肢体结构正确，不要增加额外肢体。'
            '头颈、躯干、腿爪和尾巴须符合自然解剖关系，可见部分连续连接，不能出现断肢、悬浮的头爪或凭空消失的身体。'
            '探头、躲藏等动作允许道具遮挡身体，但遮挡关系要合理，露出的头颈和爪子应从同一身体自然延伸，不能将身体误画成背景或透明缺口。'
            '禁止文字、水印和分隔线。')


def _remove_play_backdrop(tile):
    """Remove the requested green screen while keeping all photographic props."""
    image = tile.convert('RGBA')
    rgb = np.asarray(image, dtype=np.int16)
    red, green, blue = (rgb[:, :, channel] for channel in range(3))
    excess = green - np.maximum(red, blue)
    # Shadows cast on a green screen can be dark but retain the screen's hue.
    screen = (green >= 16) & (excess >= np.maximum(8, green // 5))
    border = np.concatenate((screen[0], screen[-1], screen[:, 0], screen[:, -1]))
    bright_key = (green >= 100) & (excess >= 38)
    bright_border = np.concatenate((bright_key[0], bright_key[-1], bright_key[:, 0], bright_key[:, -1]))
    if border.mean() < 0.25 or bright_border.mean() < 0.12:
        # No reliable screen: a rectangular scene is preferable to losing the prop.
        return image

    # Pad so that disjoint stretches of screen on all four sides share a seed.
    # An enclosed green iris or a detail inside a prop remains opaque.
    fill = Image.fromarray(np.pad(screen, 1, constant_values=True).astype('uint8')).copy()
    ImageDraw.floodfill(fill, (0, 0), 2)
    # Frames and handles can enclose a patch of screen. Flood such holes only
    # when a broad solid-green interior is present, leaving small eye details intact.
    inner = Image.fromarray((np.asarray(fill)[1:-1, 1:-1] == 1).astype('uint8') * 255)
    # Resolve the narrow gaps between a paw and a bowl without keying tiny eye details.
    cell = max(3, round(max(tile.size) / 160))
    cols, rows = max(1, tile.width // cell), max(1, tile.height // cell)
    solid = inner.resize((cols, rows), Image.Resampling.BOX).filter(ImageFilter.MinFilter(3))
    for row, col in zip(*np.where(np.asarray(solid) == 255)):
        seed = (1 + int((col + 0.5) * tile.width / cols), 1 + int((row + 0.5) * tile.height / rows))
        if fill.getpixel(seed) == 1:
            ImageDraw.floodfill(fill, seed, 2)
    outside = np.asarray(fill)[1:-1, 1:-1] == 2
    if outside.mean() > 0.995:
        raise ValueError('未能识别绿幕中的宠物，请重新生成')
    fringe = Image.fromarray(outside.astype('uint8') * 255).filter(ImageFilter.MaxFilter(5))
    edge = (np.asarray(fringe) > 0) & ~outside & (excess > 0)
    alpha = np.full(screen.shape, 255, dtype='uint8')
    alpha[outside] = 0
    alpha[edge] = 255 - np.clip(excess[edge] * 5, 0, 245)
    rgba = np.array(image)
    rgba[:, :, 1][edge] = np.maximum(red, blue)[edge]
    rgba[:, :, 3] = alpha
    return Image.fromarray(rgba)


def play_cutouts(generated, count):
    with Image.open(BytesIO(generated)) as image:
        sheet = image.convert('RGB')
    for index in range(count):
        left = round(index * sheet.width / count)
        right = round((index + 1) * sheet.width / count)
        tile = sheet.crop((left, 0, right, sheet.height))
        tile.thumbnail((640, 640), Image.Resampling.LANCZOS)
        subject = _remove_play_backdrop(tile)
        bounds = subject.getchannel('A').point(lambda a: 255 if a >= 55 else 0).getbbox()
        if not bounds:
            raise ValueError('无法识别宠物主体')
        output = BytesIO()
        subject.crop(bounds).save(output, 'PNG')
        yield output.getvalue()


_SEGMENT_LOCK = threading.Lock()


def _library_for_theme(theme=None):
    return NEW_YEAR_LIBRARY if theme == 'new-year' else LIBRARY


def build_prompt(theme=None):
    rng = secrets.SystemRandom()
    if theme == 'new-year':
        library, template, marker = NEW_YEAR_LIBRARY, NEW_YEAR_PROMPT, NEW_YEAR_MARKER
    else:
        library, template, marker = LIBRARY, PROMPT, MARKER
    selected = rng.sample(list(library), 9)
    actions = '\n'.join(
        f'{i + 1}. 情绪：{name}；'
        f'表情和构图：{library[name]["visual_direction"]}'
        for i, name in enumerate(selected)
    )
    return marker + template.replace('{{creative_items}}', actions)


def _font(size):
    # A single bundled rounded font keeps the whole set consistent.
    return ImageFont.truetype(str(ROOT / 'assets/fonts/ZCOOLKuaiLe-Regular.ttf'), size)


class GeneratedIdentityError(ValueError):
    """The sheet differs substantially from the supplied pet."""


class GeneratedTextError(ValueError):
    """The source image contains lettering that cannot be safely captioned."""


def _match_sheet(sheet, library=None):
    """Match all nine panels in one vision request, validating every result."""
    from services.miniprogram_pet_image_service import vision_json
    active_library = library if library is not None else LIBRARY
    cfg = get_qwen_config({'model': os.getenv('QWEN_VISION_MODEL') or 'qwen3-vl-plus'})
    if not cfg.get('api_key'):
        raise RuntimeError('未配置表情识别模型')
    # Bound prompt size as the library grows while allowing every phrase to be sampled.
    rng = secrets.SystemRandom()
    captions = {name: rng.sample(item['captions'], min(12, len(item['captions'])))
                for name, item in active_library.items()}
    prompt = (
        '图片是严格的3×3九宫格，按从左到右、从上到下编号1到9。'
        '逐格观察实际动作和神态，从候选库为每格选择一个最匹配的分类及该分类中1至3条合适文案。'
        '逐格检查图片中是否出现任何可见文字、数字、字母或文字残片；不要把毛发、眼睛、胡须或装饰误认为文字。'
        'text_present 必须是布尔值：有可见文字或文字残片为 true，没有为 false。'
        '只返回JSON对象，格式为{"items":[{"index":1,"category":"分类","captions":["文案"],"text_present":false}]}，'
        '必须返回1至9每个编号各一次，不得编造分类或文案。'
        '候选库：'
        + json.dumps(captions, ensure_ascii=False)
    )
    image = sheet.copy()
    image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
    data = BytesIO()
    image.save(data, 'JPEG', quality=88)
    result, _ = vision_json(data.getvalue(), cfg, prompt, timeout=60.0, max_retries=0,
                            completion_options={'max_tokens': 2200})
    entries = result.get('items')
    if not isinstance(entries, list) or len(entries) != 9:
        raise ValueError('表情文案识别不完整')
    by_index = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('表情文案识别格式错误')
        index = entry.get('index')
        category = entry.get('category')
        choices = entry.get('captions')
        text_present = entry.get('text_present')
        if type(text_present) is not bool:
            raise ValueError('表情文字检查格式错误')
        if text_present:
            raise GeneratedTextError('生图包含多余文字')
        if type(index) is not int or index not in range(1, 10) or index in by_index:
            raise ValueError('表情文案序号错误')
        if not isinstance(category, str) or category not in active_library or not isinstance(choices, list):
            raise ValueError('表情文案分类错误')
        allowed = set(captions[category])
        options = list(dict.fromkeys(v for v in choices if isinstance(v, str) and v in allowed))
        if not options:
            raise ValueError('表情文案识别失败')
        by_index[index] = (category, options)
    used = set()
    matches = []
    for index in range(1, 10):
        category, options = by_index[index]
        caption = rng.choice([v for v in options if v not in used] or options)
        used.add(caption)
        matches.append((caption, category))
    return matches


def _check_reference_and_text(sheet, reference_bytes):
    """Inspect each row at higher resolution against the reference photo."""
    from services.miniprogram_pet_image_service import vision_json
    cfg = get_qwen_config({'model': os.getenv('QWEN_VISION_MODEL') or 'qwen3-vl-plus'})
    if not cfg.get('api_key'):
        raise RuntimeError('未配置表情识别模型')
    with Image.open(BytesIO(reference_bytes)) as original:
        reference = original.convert('RGB')
    reference.thumbnail((512, 512), Image.Resampling.LANCZOS)
    def inspect(row):
        top = round(row * sheet.height / 3)
        bottom = round((row + 1) * sheet.height / 3)
        strip = sheet.crop((0, top, sheet.width, bottom))
        strip.thumbnail((1800, 600), Image.Resampling.LANCZOS)
        canvas = Image.new('RGB', (max(strip.width, reference.width), reference.height + strip.height + 24), 'white')
        canvas.paste(reference, ((canvas.width-reference.width)//2, 0))
        canvas.paste(strip, ((canvas.width-strip.width)//2, reference.height + 24))
        data = BytesIO()
        canvas.save(data, 'JPEG', quality=94)
        prompt = ('上方是唯一参考宠物照片，下方是一行从左至右三个独立表情。'
                  '逐张放大观察下方图片，检查是否有任何文字、文字残片、汉字、数字或字母，尤其注意下半部的淡字；'
                  '毛发、胡须、阴影和装饰不算文字。再对照上方参考照片，仅当可见身份特征明显冲突时标记身份不一致：'
                  '例如花色区域明显变了、稀疏毛发明显变浓密、体型明显不同；照片看不清的部位、角度和表情变化不要推断为不一致。'
                  '只返回JSON：{"items":[{"index":1,"text_present":false,"identity_mismatch":false},'
                  '{"index":2,"text_present":false,"identity_mismatch":false},'
                  '{"index":3,"text_present":false,"identity_mismatch":false}]}。所有字段必须填写，布尔值不确定时为false。')
        result, _ = vision_json(data.getvalue(), cfg, prompt, timeout=60.0, max_retries=0,
                                completion_options={'max_tokens': 500})
        entries = result.get('items')
        if not isinstance(entries, list) or len(entries) != 3:
            raise ValueError('表情质量检查不完整')
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or type(entry.get('index')) is not int or entry['index'] not in (1, 2, 3) or entry['index'] in seen:
                raise ValueError('表情质量检查序号错误')
            seen.add(entry['index'])
            if type(entry.get('text_present')) is not bool or type(entry.get('identity_mismatch')) is not bool:
                raise ValueError('表情质量检查格式错误')
            if entry['text_present']:
                raise GeneratedTextError('生图包含多余文字')
            if entry['identity_mismatch']:
                raise GeneratedIdentityError('生图与参考宠物明显不一致')
    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(inspect, range(3)))


@lru_cache(maxsize=1)
def _segmentation_session():
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(ROOT / 'assets/models/u2netp.onnx'),
                                sess_options=options, providers=['CPUExecutionProvider'])


def _remove_background(tile):
    """Produce an RGBA cutout using the bundled U²-Net lightweight model."""
    image = tile.convert('RGB')
    array = np.asarray(image.resize((320, 320), Image.Resampling.LANCZOS), dtype=np.float32)
    array /= max(float(array.max()), 1.0)
    array = (array - np.array([.485, .456, .406], dtype=np.float32)) / np.array([.229, .224, .225], dtype=np.float32)
    tensor = np.transpose(array, (2, 0, 1))[None, ...].astype(np.float32)
    # Only one inference at a time keeps memory use bounded on the production host.
    with _SEGMENT_LOCK:
        session = _segmentation_session()
        result = session.run(None, {session.get_inputs()[0].name: tensor})[0]
    mask = np.squeeze(result).astype(np.float32)
    minimum, maximum = float(mask.min()), float(mask.max())
    if not np.isfinite(mask).all() or maximum - minimum < 1e-6:
        raise ValueError('无法识别宠物主体')
    mask = np.clip((mask - minimum) / (maximum - minimum) * 255, 0, 255).astype(np.uint8)
    alpha = Image.fromarray(mask, 'L').resize(image.size, Image.Resampling.LANCZOS)
    alpha = alpha.point(lambda value: 0 if value < 16 else value)
    output = image.convert('RGBA')
    output.putalpha(alpha)
    return output


def _caption_image(caption):
    """Render rounded hand-drawn lettering with an outline and subtle shadow."""
    for size in range(50, 15, -2):
        font = _font(size)
        probe = ImageDraw.Draw(Image.new('L', (1, 1)))
        widths = [probe.textlength(ch, font=font) for ch in caption]
        spacing = max(2, size // 20)
        width = round(sum(widths)) + max(0, len(caption) - 1) * spacing
        padding = 18
        mask = Image.new('L', (width + 2 * padding, size * 2 + 2 * padding), 0)
        x = float(padding)
        for index, (char, char_width) in enumerate(zip(caption, widths)):
            glyph = Image.new('L', (size * 3, size * 3), 0)
            pen = ImageDraw.Draw(glyph)
            # Bold the bundled rounded font slightly; keep small text legible.
            bold = 1 if size >= 38 else 0
            pen.text((size, size), char, font=font, fill=255, stroke_width=bold, stroke_fill=255)
            angle = (-3, 2, -2, 3)[(ord(char) + index) % 4]
            glyph = glyph.rotate(angle, Image.Resampling.BICUBIC)
            positioned = Image.new('L', mask.size, 0)
            offset_y = (-2, 1, 0, 2)[index % 4] if size >= 32 else 0
            positioned.paste(glyph, (round(x) - size, padding - size + offset_y))
            mask = ImageChops.lighter(mask, positioned)
            x += char_width + spacing
        if mask.getbbox() is None:
            raise ValueError('表情文案为空')
        radius = max(3, round(size * .09))
        outline = mask.filter(ImageFilter.MaxFilter(radius * 2 + 1))
        shadow = ImageChops.offset(outline, 2, 3).filter(ImageFilter.GaussianBlur(1))
        shadow = shadow.point(lambda value: round(value * .18))
        result = Image.new('RGBA', mask.size, (0, 0, 0, 0))
        result.putalpha(shadow)
        result.paste((255, 255, 255, 255), (0, 0), outline)
        result.paste((0, 0, 0, 255), (0, 0), mask)
        bounds = result.getbbox()
        result = result.crop(bounds)
        if result.width <= 288 and result.height <= 86:
            return result
    raise ValueError('表情文案过长')


def _frame(tile, caption):
    """Place a transparent subject above a separately reserved caption area."""
    subject = _remove_background(tile)
    bbox = subject.getchannel('A').point(lambda value: 255 if value >= 80 else 0).getbbox()
    if not bbox:
        raise ValueError('无法识别宠物主体')
    subject = subject.crop(bbox)
    if caption is None:
        subject.thumbnail((288, 288), Image.Resampling.LANCZOS)
        canvas = Image.new('RGBA', (320, 320), (0, 0, 0, 0))
        canvas.alpha_composite(subject, ((320 - subject.width) // 2, (320 - subject.height) // 2))
        return canvas
    text = _caption_image(caption)
    text_top = 310 - text.height
    # Scale the actual foreground to fit above the caption, keeping even a low
    # face or unusual pose out of the lettering without guessing face locations.
    subject.thumbnail((250, text_top - 24), Image.Resampling.LANCZOS)
    subject_top = max(8, text_top - 10 - subject.height)
    canvas = Image.new('RGBA', (320, 320), (0, 0, 0, 0))
    canvas.alpha_composite(subject, ((320 - subject.width) // 2, subject_top))
    draw = ImageDraw.Draw(canvas)
    draw.polygon([(32, 64), (53, 78), (46, 83), (29, 75)], fill='#edae00')
    draw.polygon([(56, 45), (63, 68), (56, 70), (47, 49)], fill='#edae00')
    canvas.alpha_composite(text, ((320 - text.width) // 2, text_top))
    return canvas


def make_emoji(sheet_bytes, with_caption=True, reference_bytes=None, theme=None):
    with Image.open(BytesIO(sheet_bytes)) as image:
        sheet = image.convert('RGB')
    if min(sheet.size) < 96 or max(sheet.size) / min(sheet.size) > 1.1:
        raise ValueError('表情九宫格尺寸异常')
    if reference_bytes is not None:
        _check_reference_and_text(sheet, reference_bytes)
    active_library = _library_for_theme(theme)
    matches = (_match_sheet(sheet) if theme is None else _match_sheet(sheet, library=active_library)) if with_caption else [(None, None)] * 9
    items = []
    for i in range(9):
        row, col = divmod(i, 3)
        w, h = sheet.size
        tile = sheet.crop((round(col*w/3), round(row*h/3), round((col+1)*w/3), round((row+1)*h/3)))
        tile.thumbnail((420, 420), Image.Resampling.LANCZOS)
        caption, _category = matches[i]
        png = BytesIO()
        _frame(tile, caption).save(png, 'PNG')
        items.append({'caption': caption or '', 'png': png.getvalue()})
    return items


def make_grid(items):
    """Build the public nine-panel preview with the same transparent assets."""
    if len(items) != 9:
        raise ValueError('表情数量异常')
    grid = Image.new('RGBA', (960, 960), (0, 0, 0, 0))
    for index, item in enumerate(items):
        with Image.open(BytesIO(item['png'])) as im:
            grid.alpha_composite(im.convert('RGBA'), ((index % 3) * 320, (index // 3) * 320))
    result = BytesIO()
    grid.save(result, 'PNG')
    return result.getvalue()
