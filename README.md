# pairwise-powersave-animation

## 领域

应用开发

## 主题

省电模式与动画降级

## 说明

动画按省电、转场按系统、恢复按帧率。

## 目录

- `mobile/__init__.py`
- `mobile/powersave.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_powersave.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
