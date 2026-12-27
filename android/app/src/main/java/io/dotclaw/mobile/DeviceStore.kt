package io.dotclaw.mobile

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.GeneralSecurityException
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

internal interface DeviceStore {
    fun read(): LocalData?
    fun write(data: LocalData)
    fun clear()
}

internal fun seal(data: LocalData, key: SecretKey): ByteArray {
    val cipher = Cipher.getInstance("AES/GCM/NoPadding")
    cipher.init(Cipher.ENCRYPT_MODE, key)
    return cipher.iv + cipher.doFinal(json.toJson(data).toByteArray())
}

internal fun unseal(bytes: ByteArray, key: SecretKey): LocalData {
    if (bytes.size < 28) throw GeneralSecurityException()
    val cipher = Cipher.getInstance("AES/GCM/NoPadding")
    cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, bytes, 0, 12))
    val plain = cipher.doFinal(bytes, 12, bytes.size - 12)
    return json.fromJson(plain.toString(Charsets.UTF_8), LocalData::class.java)
        ?: throw GeneralSecurityException()
}

// 单一绑定。换机前销毁旧密钥和文件，系统备份及设备迁移均不携带资料。
internal class EncryptedStore(context: Context) : DeviceStore {
    private val file = File(context.noBackupFilesDir, "device.bin")
    private val temp = File(context.noBackupFilesDir, "device.part")
    private val alias = "io.dotclaw.mobile.binding"
    private val keys by lazy { KeyStore.getInstance("AndroidKeyStore").apply { load(null) } }

    override fun read(): LocalData? {
        if (!file.exists()) return null
        val key = keys.getKey(alias, null) as? SecretKey ?: throw GeneralSecurityException()
        return unseal(file.readBytes(), key)
    }

    override fun write(data: LocalData) {
        val key = keys.getKey(alias, null) as? SecretKey ?: KeyGenerator.getInstance(
            KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore"
        ).run {
            init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build())
            generateKey()
        }
        val encrypted = seal(data, key)
        FileOutputStream(temp).use {
            it.write(encrypted)
            it.fd.sync()
        }
        Files.move(temp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }

    override fun clear() {
        keys.deleteEntry(alias)
        Files.deleteIfExists(file.toPath())
        Files.deleteIfExists(temp.toPath())
    }
}
