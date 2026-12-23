import re
from ipaddress import IPv4Address

from django import forms


def select(label, *choices):
    return forms.ChoiceField(label=label, choices=choices, initial=choices[0][0])


def search(label, placeholder, required=False):
    return forms.CharField(label=label, required=required, max_length=256,
                           widget=forms.TextInput(attrs={"placeholder": placeholder, "autocomplete": "off"}))


def entries(text):
    return [s.strip() for s in re.split("[,，]", text) if s.strip()]


def ip_range(text):
    try:
        parts = [IPv4Address(value.strip()) for value in text.split("-")]
        if len(parts) > 2 or parts[0] > parts[-1]:
            raise ValueError
    except ValueError:
        raise forms.ValidationError("请输入有效的 IPv4 地址或起止地址，范围用短横线连接。") from None
    return {"start": str(parts[0]), "end": str(parts[-1])}


def mac(text):
    if not re.fullmatch(r"(?:[\da-fA-F]{2}[:-]){5}[\da-fA-F]{2}", text):
        raise forms.ValidationError("MAC 地址应包含六组十六进制数，用短横线或冒号连接。")
    return text.replace(":", "-").lower()


def group_path(value):
    if not value.startswith("/"):
        raise forms.ValidationError("组路径应以 / 开头。")
    return value


class OverviewForm(forms.Form):
    interface = search("网口", "全部 WAN 口")
    unit = select("流速单位", ("bytes", "字节 / 秒"), ("bits", "比特 / 秒"))

    def clean_interface(self):
        value = self.cleaned_data["interface"]
        if value and not re.fullmatch(r"[\w.,:-]+", value):
            raise forms.ValidationError("请输入网口名称，多个网口用逗号分隔。")
        return value

    def payload(self):
        return {"filter": {k: v for k, v in self.cleaned_data.items() if v}}


class ConsoleOnlineForm(forms.Form):
    status = select("用户状态", ("all", "全部状态"), ("active", "活跃"), ("frozen", "已冻结"))
    terminal = select("终端类型", ("all", "全部终端"), ("pc", "PC"), ("mobile", "移动终端"),
                      ("other", "其他终端"), ("unknown", "正在识别"))
    q = search("搜索在线用户", "登录名、显示名、所属组、IP、认证方式")


class OnlineForm(forms.Form):
    status = select("用户状态", ("all", "全部状态"), ("active", "活跃"), ("frozen", "已冻结"))
    terminal = select("终端类型", ("all", "全部终端"), ("pc", "PC"), ("mobile", "移动终端"), ("multi", "多终端"))
    kind = select("查询类型", ("user", "用户名"), ("ip", "IP 地址"), ("mac", "MAC 地址"))
    q = search("搜索内容", "多个值用逗号分隔")

    def clean(self):
        data = super().clean()
        values = entries(data.get("q", ""))
        if data.get("kind") == "ip":
            for value in values:
                ip_range(value)
        elif data.get("kind") == "mac":
            values = [mac(v) for v in values]
        data["values"] = values
        return data

    def payload(self):
        d = self.cleaned_data
        params = {"status": d["status"], "terminal": d["terminal"]}
        if d["values"]:
            params["filter"] = {"type": d["kind"], "value": d["values"]}
        return params


class RankForm(forms.Form):
    sort = forms.ChoiceField(choices=(("up", "上行流量"), ("down", "下行流量")), initial="down", widget=forms.HiddenInput)
    top = forms.IntegerField(label="排行数量", min_value=1, max_value=500, initial=20)
    line = forms.IntegerField(label="线路号", min_value=0, initial=0, help_text="0 表示全部线路")
    kind = select("筛选方式", ("groups", "按组"), ("users", "按用户"), ("ips", "按 IP"))
    q = search("筛选内容", "多个值用逗号分隔")

    def clean(self):
        data = super().clean()
        values = entries(data.get("q", ""))
        if data.get("kind") == "groups":
            for value in values:
                group_path(value)
        elif data.get("kind") == "ips":
            for value in values:
                if "-" in value:
                    raise forms.ValidationError("用户排行不支持 IP 范围，请填写单个 IP。")
                ip_range(value)
        data["values"] = values
        return data

    def payload(self):
        d = self.cleaned_data
        # AC selects its top N by total bytes. Apply the requested limit after sorting by direction.
        params = {"top": self.fields["top"].max_value, "line": str(d["line"])}
        if d["values"]:
            params[d["kind"]] = d["values"]
        return {"filter": params}


class AppRankForm(RankForm):
    kind = select("筛选方式", ("groups", "按组"))
    q = search("组路径", "如 /研发部，多个组用逗号分隔")


class DirectoryForm(forms.Form):
    kind = select("查询类型", ("user", "用户名"), ("ip", "IP 或 IP 段"), ("mac", "MAC 地址"),
                  ("account", "用户详情"), ("group", "组上网策略"))
    q = search("查询内容", "输入用户名、地址或组路径")
    user_status = select("账号状态", ("all", "全部账号"), ("enabled", "已启用"), ("disabled", "已禁用"))
    father_path = search("所属组", "如 /研发部")
    public = forms.BooleanField(label="仅多人账号", required=False)
    start = forms.DateField(label="到期日从", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="到期日到", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    attribute = search("自定义属性", "属性名")
    value = search("属性值", "对应的值")

    def clean(self):
        data = super().clean()
        q, kind = data.get("q"), data.get("kind")
        if not q:
            if "q" in self.data:
                raise forms.ValidationError("请填写查询内容。")
            return data
        if kind == "account":
            return data
        if kind == "group":
            group_path(q)
            return data
        data["search_value"] = ip_range(q) if kind == "ip" else mac(q) if kind == "mac" else q
        if data.get("father_path"):
            group_path(data["father_path"])
        start, end = data.get("start"), data.get("end")
        if bool(start) != bool(end) or (start and start > end):
            raise forms.ValidationError("请填写完整、顺序正确的账号到期日期范围。")
        if bool(data.get("attribute")) != bool(data.get("value")):
            raise forms.ValidationError("自定义属性名和属性值需同时填写。")
        return data

    def payload(self):
        d = self.cleaned_data
        extend = {"user_status": d["user_status"]}
        if d["father_path"]:
            extend["father_path"] = d["father_path"]
        if d["public"]:
            extend["public"] = True
        if d["start"]:
            extend["expire"] = {"start": d["start"].isoformat(), "end": d["end"].isoformat()}
        if d["attribute"]:
            extend["custom_cfg"] = {d["attribute"]: d["value"]}
        return {"search_type": d["kind"], "search_value": d["search_value"], "extend": extend}


class PolicyForm(forms.Form):
    status = select("状态", ("all", "全部状态"), ("enabled", "已启用"), ("disabled", "已禁用"))
    q = search("搜索策略", "搜索名称、类型、适用对象或应用")
