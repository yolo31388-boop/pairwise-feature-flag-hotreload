# pairwise-feature-flag-hotreload

## 领域

应用开发

## 主题

灰度开关热生效与分组稳定

## 说明

配置按账号维度重置、生效按订阅通知、分组按稳定哈希。

## 目录

- `full/__init__.py`
- `full/featflag.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_featflag.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
