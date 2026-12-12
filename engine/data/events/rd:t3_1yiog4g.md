El reto expone un juego de Snake con un premio validado solo en el navegador. Extraemos credenciales con XOR y entramos a un contenedor Docker por SSH. Escalamos a root con inyección de comandos en un binario SUID (`snakectl`). Desde root, encontramos una clave SSH que nos saca del contenedor hacia el host real. Ahí, un PDF cifrado revela una credencial para un panel web interno. Ese panel permite cambiar la contraseña de root sin pedir la actual, lo que entrega el acceso final.

via reddit r/cybersecurity: TheHackerLabs: Snake — Writeup de Linux, SUID y escape de Docker
