savedcmd_carga_link.mod := printf '%s\n'   carga_link.o | awk '!x[$$0]++ { print("./"$$0) }' > carga_link.mod
