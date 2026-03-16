/**
 * WebRTC Manager — Mesh-топология для видео/аудио
 * Signaling через Socket.IO
 */
class WebRTCManager {
    constructor(socket, localStream, onRemoteStream) {
        this.socket = socket;
        this.localStream = localStream;
        this.onRemoteStream = onRemoteStream;
        this.peers = {}; // sid -> RTCPeerConnection
        this.pendingCandidates = {}; // sid -> [candidates]

        this.config = {
            iceServers: [
                { urls: 'stun:stun.l.google.com:19302' },
                { urls: 'stun:stun1.l.google.com:19302' },
            ]
        };
    }

    async connectToPeer(remoteSid) {
        if (this.peers[remoteSid]) return; // already connected
        const pc = this._createPeerConnection(remoteSid);
        this.peers[remoteSid] = pc;

        // Add local tracks
        if (this.localStream) {
            this.localStream.getTracks().forEach(track => {
                pc.addTrack(track, this.localStream);
            });
        }

        // Create offer
        try {
            const offer = await pc.createOffer();
            await pc.setLocalDescription(offer);
            this.socket.emit('webrtc_offer', {
                target_sid: remoteSid,
                offer: pc.localDescription
            });
        } catch (e) {
            console.error('Error creating offer for', remoteSid, e);
        }
    }

    async handleOffer(fromSid, offer) {
        let pc = this.peers[fromSid];
        if (!pc) {
            pc = this._createPeerConnection(fromSid);
            this.peers[fromSid] = pc;
        }

        // Add local tracks
        if (this.localStream) {
            const senders = pc.getSenders();
            if (senders.length === 0) {
                this.localStream.getTracks().forEach(track => {
                    pc.addTrack(track, this.localStream);
                });
            }
        }

        try {
            await pc.setRemoteDescription(new RTCSessionDescription(offer));
            // Apply pending ICE candidates
            if (this.pendingCandidates[fromSid]) {
                for (const c of this.pendingCandidates[fromSid]) {
                    await pc.addIceCandidate(new RTCIceCandidate(c));
                }
                delete this.pendingCandidates[fromSid];
            }
            const answer = await pc.createAnswer();
            await pc.setLocalDescription(answer);
            this.socket.emit('webrtc_answer', {
                target_sid: fromSid,
                answer: pc.localDescription
            });
        } catch (e) {
            console.error('Error handling offer from', fromSid, e);
        }
    }

    async handleAnswer(fromSid, answer) {
        const pc = this.peers[fromSid];
        if (pc) {
            try {
                await pc.setRemoteDescription(new RTCSessionDescription(answer));
                // Apply pending ICE candidates
                if (this.pendingCandidates[fromSid]) {
                    for (const c of this.pendingCandidates[fromSid]) {
                        await pc.addIceCandidate(new RTCIceCandidate(c));
                    }
                    delete this.pendingCandidates[fromSid];
                }
            } catch (e) {
                console.error('Error handling answer from', fromSid, e);
            }
        }
    }

    async handleIce(fromSid, candidate) {
        const pc = this.peers[fromSid];
        if (pc) {
            if (pc.remoteDescription) {
                try {
                    await pc.addIceCandidate(new RTCIceCandidate(candidate));
                } catch (e) {
                    console.error('Error adding ICE candidate from', fromSid, e);
                }
            } else {
                // Queue it
                if (!this.pendingCandidates[fromSid]) {
                    this.pendingCandidates[fromSid] = [];
                }
                this.pendingCandidates[fromSid].push(candidate);
            }
        }
    }

    _createPeerConnection(remoteSid) {
        const pc = new RTCPeerConnection(this.config);

        pc.onicecandidate = (event) => {
            if (event.candidate) {
                this.socket.emit('webrtc_ice', {
                    target_sid: remoteSid,
                    candidate: event.candidate
                });
            }
        };

        pc.ontrack = (event) => {
            if (event.streams && event.streams[0]) {
                this.onRemoteStream(remoteSid, event.streams[0]);
            }
        };

        pc.oniceconnectionstatechange = () => {
            if (pc.iceConnectionState === 'disconnected' || pc.iceConnectionState === 'failed') {
                this._removePeer(remoteSid);
            }
        };

        return pc;
    }

    _removePeer(sid) {
        if (this.peers[sid]) {
            this.peers[sid].close();
            delete this.peers[sid];
        }
    }

    closeAll() {
        Object.keys(this.peers).forEach(sid => this._removePeer(sid));
    }
}
