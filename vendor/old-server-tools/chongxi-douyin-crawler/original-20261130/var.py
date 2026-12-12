# -*- coding: utf-8 -*-

from contextvars import ContextVar

source_keyword_var: ContextVar[str] = ContextVar("source_keyword", default="")
crawler_type_var: ContextVar[str] = ContextVar("crawler_type", default="")
request_keyword_var: ContextVar[str] = ContextVar("request_keyword", default="")
# 数据保存模式：test=测试模式，prod=正式模式
data_save_mode_var: ContextVar[str] = ContextVar("data_save_mode", default="prod")
