"""把 OCI 格式的 docker save 包转成老式 docker save 格式。

为什么要转：Docker 25+ / containerd 镜像存储下 `docker save` 产出的是 OCI 归档
（index.json + oci-layout + blobs/sha256/...）。老版本 Docker（20.10 ~ 24）和各路
NAS/运维面板的「导入镜像」只认老格式：

    <layerid>/layer.tar     ← 未压缩的层
    <configid>.json         ← 镜像配置
    manifest.json           ← RepoTags / Layers 清单
    repositories            ← 名字到 tag 的映射

老格式加载兼容性最好，代价是层要解压，包体变大。
"""

import gzip
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile

SRC = sys.argv[1] if len(sys.argv) > 1 else "/tmp/ghzip-2.0.tar"
DST = sys.argv[2] if len(sys.argv) > 2 else "/tmp/ghzip-2.0-legacy.tar"
REPO_TAG = sys.argv[3] if len(sys.argv) > 3 else "ghzip:2.0"

work = tempfile.mkdtemp(prefix="oci2legacy-")
try:
    # 1. 解出 OCI 归档
    print("  解包 OCI 归档…")
    with tarfile.open(SRC) as t:
        t.extractall(work)

    def blob(digest: str) -> str:
        return os.path.join(work, "blobs", "sha256", digest.split(":", 1)[1])

    def load_json(path: str) -> dict:
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    # 2. index.json -> 镜像索引 -> 具体平台的 manifest
    index = load_json(os.path.join(work, "index.json"))
    desc = index["manifests"][0]
    img_index = load_json(blob(desc["digest"]))
    if "manifests" in img_index:
        # 多平台索引，取第一个（我们是单平台构建）
        platform_desc = img_index["manifests"][0]
    else:
        platform_desc = desc
    manifest = load_json(blob(platform_desc["digest"]))

    config_digest = manifest["config"]["digest"]
    layer_digests = [l["digest"] for l in manifest["layers"]]
    print(f"  config={config_digest[:19]}…  layers={len(layer_digests)} 个")

    # 3. 写老格式 tar
    print("  写出老格式 tar（层要解压，会比较慢）…")
    layer_names = []
    with tarfile.open(DST, "w") as out:
        for i, dg in enumerate(layer_digests):
            src = blob(dg)
            # OCI 里的层是 gzip 压缩的，老格式要未压缩的 layer.tar
            with open(src, "rb") as f:
                head = f.read(2)
            raw_path = src + ".raw"
            if head == b"\x1f\x8b":
                with gzip.open(src, "rb") as fin, open(raw_path, "wb") as fout:
                    shutil.copyfileobj(fin, fout, 1024 * 1024)
            else:
                shutil.copy2(src, raw_path)

            name = f"{dg.split(':', 1)[1]}/layer.tar"
            out.add(raw_path, arcname=name)
            layer_names.append(name)
            os.unlink(raw_path)
            print(f"    层 {i + 1}/{len(layer_digests)}  {name}")

        cfg_name = f"{config_digest.split(':', 1)[1]}.json"
        out.add(blob(config_digest), arcname=cfg_name)

        legacy_manifest = [{
            "Config": cfg_name,
            "RepoTags": [REPO_TAG],
            "Layers": layer_names,
        }]
        data = json.dumps(legacy_manifest, indent=2).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        out.addfile(info, io.BytesIO(data))

        repo, tag = REPO_TAG.rsplit(":", 1)
        repos = {repo: {tag: layer_names[-1].split("/")[0]}}
        data = json.dumps(repos, indent=2).encode()
        info = tarfile.TarInfo("repositories")
        info.size = len(data)
        out.addfile(info, io.BytesIO(data))

    print("  完成")
    print(f"  输出: {DST}  {os.path.getsize(DST) / 1048576:.1f} MB")
finally:
    shutil.rmtree(work, ignore_errors=True)
