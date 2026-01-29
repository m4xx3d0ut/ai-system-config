#!/usr/bin/env sh

kubectl -n ai scale deploy tgi-dsc2-lite-16b tgi-qwen2p5-coder-14b tgi-qwen2p5-coder-7b tgi-starcoder2-15b vllm-dsc2-lite-16b vllm-glm-4-5-air vllm-glm-edge-1p5b vllm-glm-edge-4b vllm-qwen2p5-coder-14b vllm-qwen2p5-coder-7b vllm-starcoder2-15b --replicas=0

