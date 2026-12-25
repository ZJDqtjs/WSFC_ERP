# 项目约定

用户说“mygo”时，表示将当前任务的改动提交到 Git 并同步远端，然后在阿里云服务器的项目目录拉取更新，运行 `deploy/deploy.sh` 重新部署并检查服务状态。

用户确认“mygo”包含向本项目 GitHub 远端 `github.com/ZJDqtjs/WSFC_ERP` 同步 `dev` 分支的授权。

部署前确认目标分支和工作区状态，避免覆盖服务器上的未提交改动。
